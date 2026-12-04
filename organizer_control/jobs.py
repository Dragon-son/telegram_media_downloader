"""Durable SQLite queue. This module never starts a worker or claims connectivity."""
import contextlib
import hashlib
import json
import math
import os
import re
import sqlite3
import uuid
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .errors import ConflictError, NotFoundError, ValidationError
from .persistence import sanitize

STATUSES = ('queued', 'running', 'downloading', 'organizing', 'cancelling', 'cancelled',
            'completed', 'skipped', 'failed', 'interrupted')
ACTIVE = ('running', 'downloading', 'organizing')
JSON_FIELDS = ('payload', 'source', 'snapshot', 'result')


def now():
    return datetime.now(timezone.utc).isoformat(timespec='milliseconds')


def encode(value):
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise ValidationError('任务数据必须是有限 JSON 数据') from exc


def pagination(limit, offset):
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 1000:
        raise ValidationError('limit 必须是 1..1000 的整数')
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        raise ValidationError('offset 必须是非负整数')


def stable_archive_result(previous, committed):
    """Adopt a commit without moving existing job/index URLs or tombstones."""
    from organizer.engine import _source_key
    if (_source_key(previous['plugin_id'], previous['source']) !=
            _source_key(committed['plugin_id'], committed['source'])):
        raise ConflictError('归档来源或规则身份已变化')
    records = {item['key']: item for item in committed['items']}
    upgraded = previous.get('plugin_version') != committed.get('plugin_version')
    if len(records) != len(committed['items']):
        raise ConflictError('归档提交包含重复稳定 key')
    selected, seen = [], set()
    for old in previous['items']:
        key = old['key']
        if key in seen:
            raise ConflictError('归档任务包含重复稳定 key')
        seen.add(key)
        current = records.get(key)
        if current is not None:
            if old.get('archive_deleted') or any(old.get(field) != current.get(field) for field in ('directory', 'relative_directory')):
                raise ConflictError('归档稳定目录已变化或已删除作品被恢复')
            if upgraded:
                selected.append(current)
            else:
                # Mutable schema/card fields are not corrected from an older
                # publication: that would silently enable degraded actions.
                # Same-version sidecar commits only refresh matching file facts.
                files = old.get('files')
                identity = lambda entries: [(entry.get('relative_path'), entry.get('role'), entry.get('media_id')) for entry in entries]
                if isinstance(files, list) and identity(files) == identity(current['files']):
                    selected.append(dict(old, files=current['files']))
                else:
                    selected.append(old)
        elif old.get('archive_deleted') or key in committed.get('_deleted', {}):
            selected.append(dict(old, archive_deleted=old.get('archive_deleted') or now()))
        else:
            raise ConflictError('最新归档缺少已有作品，未改写任务结果')
    selected.extend(item for item in committed['items'] if item['key'] not in seen)
    result = ({key: value for key, value in committed.items() if not key.startswith('_')}
              if upgraded else dict(previous))
    if 'archive_identity_owner' in previous:
        result['archive_identity_owner'] = previous['archive_identity_owner']
    result['items'] = selected
    # Telegram identity representations and separately refreshed snapshots are
    # owned by SQLite; an index-only read must not erase a newer reaction read.
    source = dict(result['source'])
    for field in ('chat_id', 'message_id', 'media_group_id', 'reaction_counts',
                  'reaction_counts_checked_at', 'chat_title', 'chat_type', 'source_url'):
        if field in previous['source']:
            source[field] = previous['source'][field]
    result['source'] = source
    return result


class JobStore:
    def __init__(self, db_path, recover=True, secrets_provider=None):
        self.path = Path(db_path).absolute()
        self.db_path = self.path
        self.secrets_provider = secrets_provider
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.path.is_symlink():
            raise ValidationError('任务数据库不能是符号链接')
        fd = os.open(str(self.path), os.O_CREAT | os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0), 0o600)
        os.fchmod(fd, 0o600)
        os.close(fd)
        with self._connection() as conn:
            conn.execute('PRAGMA journal_mode=WAL')
            conn.executescript('''
                CREATE TABLE IF NOT EXISTS jobs (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT NOT NULL UNIQUE,
                    kind TEXT NOT NULL, channel_id TEXT, status TEXT NOT NULL,
                    step TEXT NOT NULL, progress REAL NOT NULL DEFAULT 0,
                    payload TEXT NOT NULL, source TEXT NOT NULL, snapshot TEXT NOT NULL,
                    plugin_id TEXT, plugin_version TEXT, dedupe_key TEXT UNIQUE,
                    result TEXT, error TEXT, attempts INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL, updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS jobs_status_seq ON jobs(status,seq);
                CREATE INDEX IF NOT EXISTS jobs_channel ON jobs(channel_id);
                CREATE TABLE IF NOT EXISTS steps (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, job_id TEXT NOT NULL REFERENCES jobs(id),
                    time TEXT NOT NULL, status TEXT NOT NULL, step TEXT NOT NULL,
                    progress REAL NOT NULL, error TEXT
                );
                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, time TEXT NOT NULL,
                    level TEXT NOT NULL, message TEXT NOT NULL, job_id TEXT
                );
                CREATE TABLE IF NOT EXISTS cursors (channel_id TEXT PRIMARY KEY, cursor INTEGER NOT NULL, updated_at TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS control_state (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                PRAGMA user_version=1;
            ''')
        if recover:
            self.recover_interrupted()

    @contextlib.contextmanager
    def _connection(self):
        conn = sqlite3.connect(str(self.path), timeout=15)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute('PRAGMA busy_timeout=15000')
            conn.execute('PRAGMA foreign_keys=ON')
            conn.execute('PRAGMA synchronous=FULL')
            with conn:
                yield conn
        finally:
            conn.close()

    def _clean(self, message):
        secrets = self.secrets_provider() if self.secrets_provider else ()
        return sanitize(message, secrets)

    def _event(self, conn, level, message, job_id=None):
        conn.execute('INSERT INTO events(time,level,message,job_id) VALUES(?,?,?,?)',
                     (now(), level.lower(), self._clean(message), job_id))

    def _step(self, conn, row):
        conn.execute('INSERT INTO steps(job_id,time,status,step,progress,error) VALUES(?,?,?,?,?,?)',
                     (row['id'], now(), row['status'], row['step'], row['progress'], row['error']))

    def _row(self, row):
        if row is None:
            raise NotFoundError('任务不存在')
        result = dict(row)
        result.pop('seq', None)
        for field in JSON_FIELDS:
            result[field] = json.loads(result[field]) if result[field] is not None else None
        if result['plugin_version'] is not None:
            result['plugin_version'] = json.loads(result['plugin_version'])
        return result

    def _get(self, conn, job_id):
        return self._row(conn.execute('SELECT * FROM jobs WHERE id=?', (str(job_id),)).fetchone())

    def get(self, job_id):
        with self._connection() as conn:
            result = self._get(conn, job_id)
            result['steps'] = [dict(r) for r in conn.execute('SELECT time,status,step,progress,error FROM steps WHERE job_id=? ORDER BY id', (str(job_id),))]
            return result

    def archive_completed_times(self):
        """First completion is unaffected by mutable updated_at/reaction reads."""
        with self._connection() as conn:
            return {row['job_id']: row['completed_at'] for row in conn.execute(
                "SELECT job_id,MIN(time) AS completed_at FROM steps WHERE status='completed' GROUP BY job_id")}

    def _dedupe(self, kind, source, source_key, snapshot, plugin_id, plugin_version, explicit):
        if explicit is not None:
            if not isinstance(explicit, str) or not explicit:
                raise ValidationError('dedupe_key 必须是非空字符串')
            return explicit
        if source_key is None and not source:
            return None
        if source_key is None:
            identity = {'chat_id': source.get('chat_id')}
            if source.get('media_group_id'):
                identity['media_group_id'] = str(source['media_group_id'])
            else:
                identity['message_id'] = source.get('message_id')
        else:
            identity = source_key
        # Cursors and UI titles are not processing rules and must not create duplicate movies.
        rule = {k: v for k, v in snapshot.items() if k not in
                ('last_read_message_id', 'ids_to_retry', 'title', 'id')}
        key = encode([kind, identity, rule, plugin_id, plugin_version])
        return hashlib.sha256(key.encode('utf-8')).hexdigest()

    def _enqueue(self, conn, kind, channel_id=None, payload=None, source_key=None, *, source=None,
                 snapshot=None, plugin_id=None, plugin_version=None, dedupe_key=None,
                 status='queued', step='waiting_connection'):
        if not isinstance(kind, str) or not re.fullmatch(r'[A-Za-z][A-Za-z0-9_-]{0,63}', kind):
            raise ValidationError('无效任务 kind')
        if status not in STATUSES or not isinstance(step, str) or len(step) > 200:
            raise ValidationError('无效任务状态/步骤')
        if channel_id is not None and not isinstance(channel_id, (str, int)):
            raise ValidationError('channel_id 必须是字符串')
        payload = {} if payload is None else payload
        source, snapshot = source or {}, snapshot or {}
        if not isinstance(source, Mapping) or not isinstance(snapshot, Mapping):
            raise ValidationError('source/snapshot 必须是对象')
        encoded = [encode(value) for value in (payload, source, snapshot)]
        dedupe = self._dedupe(kind, source, source_key, snapshot, plugin_id, plugin_version, dedupe_key)
        if dedupe:
            existing = conn.execute('SELECT * FROM jobs WHERE dedupe_key=?', (dedupe,)).fetchone()
            if existing:
                return self._row(existing)
        job_id, timestamp = uuid.uuid4().hex, now()
        try:
            conn.execute('''INSERT INTO jobs(id,kind,channel_id,status,step,payload,source,snapshot,
                            plugin_id,plugin_version,dedupe_key,created_at,updated_at)
                            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                         (job_id, kind, str(channel_id) if channel_id is not None else None, status, step,
                          *encoded, plugin_id, encode(plugin_version) if plugin_version is not None else None,
                          dedupe, timestamp, timestamp))
        except sqlite3.IntegrityError:
            if dedupe:
                existing = conn.execute('SELECT * FROM jobs WHERE dedupe_key=?', (dedupe,)).fetchone()
                if existing:
                    return self._row(existing)
            raise
        row = self._get(conn, job_id)
        self._step(conn, row)
        self._event(conn, 'info', '任务已持久排队: ' + kind, job_id)
        return row

    def enqueue(self, kind, channel_id=None, payload=None, source_key=None, *, source=None,
                snapshot=None, plugin_id=None, plugin_version=None, dedupe_key=None,
                status='queued', step='waiting_connection'):
        # A mapping in the second position is retained as a convenient no-channel payload alias.
        if isinstance(channel_id, Mapping) and payload is None:
            payload, channel_id = channel_id, None
        with self._connection() as conn:
            conn.execute('BEGIN IMMEDIATE')
            return self._enqueue(conn, kind, channel_id, payload, source_key, source=source, snapshot=snapshot,
                                 plugin_id=plugin_id, plugin_version=plugin_version, dedupe_key=dedupe_key,
                                 status=status, step=step)

    def _update(self, conn, job_id, **fields):
        allowed = {'status', 'step', 'progress', 'error', 'result', 'payload', 'plugin_version'}
        if set(fields) - allowed:
            raise ValidationError('不可更新的任务字段: ' + ', '.join(sorted(set(fields) - allowed)))
        row = self._get(conn, job_id)
        # A cancellation request is the durable ownership boundary. Late
        # callbacks cannot publish completion/error/payload data afterwards.
        if row['status'] == 'cancelled':
            return row
        if row['status'] == 'cancelling' and fields.get('status') not in ('cancelling', 'cancelled'):
            return row
        if 'status' in fields and fields['status'] not in STATUSES:
            raise ValidationError('无效任务状态')
        if 'step' in fields and (not isinstance(fields['step'], str) or len(fields['step']) > 200):
            raise ValidationError('无效任务步骤')
        if 'progress' in fields:
            value = fields['progress']
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or not 0 <= value <= 100:
                raise ValidationError('progress 必须是 0..100 的有限数字')
        if 'error' in fields and fields['error'] is not None:
            fields['error'] = self._clean(fields['error'])
        if 'plugin_version' in fields and (type(fields['plugin_version']) is not int or fields['plugin_version'] < 1):
            raise ValidationError('plugin_version 必须是正整数')
        sql_values = {k: (encode(v) if k in JSON_FIELDS or k == 'plugin_version' else v) for k, v in fields.items()}
        if sql_values:
            sql_values['updated_at'] = now()
            conn.execute('UPDATE jobs SET ' + ','.join(k + '=?' for k in sql_values) + ' WHERE id=?',
                         (*sql_values.values(), str(job_id)))
        result = self._get(conn, job_id)
        if any(k in fields for k in ('status', 'step', 'progress', 'error')):
            self._step(conn, result)
        if result['status'] != row['status'] or 'error' in fields:
            self._event(conn, 'error' if result['status'] == 'failed' else 'info',
                        '任务状态: {} -> {}{}'.format(row['status'], result['status'],
                         '；' + result['error'] if result['error'] else ''), str(job_id))
        return result

    def update(self, job_id, **fields):
        with self._connection() as conn:
            conn.execute('BEGIN IMMEDIATE')
            return self._update(conn, job_id, **fields)

    def list(self, status=None, limit=100, offset=0):
        pagination(limit, offset)
        if status and status not in STATUSES:
            raise ValidationError('无效 status 过滤条件')
        clause, params = (' WHERE status=?', (status,)) if status else ('', ())
        with self._connection() as conn:
            total = conn.execute('SELECT count(*) FROM jobs' + clause, params).fetchone()[0]
            rows = conn.execute('SELECT * FROM jobs' + clause + ' ORDER BY seq DESC LIMIT ? OFFSET ?', (*params, limit, offset))
            return {'jobs': [self._row(r) for r in rows], 'total': total}

    def list_grouped(self, status=None, limit=100, offset=0):
        """Group one consistent SQL snapshot before status filtering/pagination.

        This explicit history view scans all job rows, but never per-job steps or
        Telegram. Do not use it as runtime's bounded transfer-context lookup.
        """
        from .queue_groups import group_jobs
        pagination(limit, offset)
        if status and status not in STATUSES:
            raise ValidationError('无效 status 过滤条件')
        with self._connection() as conn:
            rows = [self._row(row) for row in conn.execute('SELECT * FROM jobs ORDER BY seq DESC')]
        groups = group_jobs(rows, status=status or '')
        return {'jobs': groups[offset:offset + limit], 'total': len(groups),
                'offset': offset, 'limit': limit, 'group_by': 'message'}

    def claim(self, job_id=None):
        with self._connection() as conn:
            conn.execute('BEGIN IMMEDIATE')
            row = conn.execute('SELECT id FROM jobs WHERE status=?' + (' AND id=?' if job_id else '') + ' ORDER BY seq LIMIT 1',
                               ('queued', str(job_id)) if job_id else ('queued',)).fetchone()
            if not row:
                return None
            return self._update(conn, row['id'], status='running', step='starting')

    def retry(self, job_id):
        with self._connection() as conn:
            conn.execute('BEGIN IMMEDIATE')
            job = self._get(conn, job_id)
            if job['status'] not in ('failed', 'interrupted'):
                raise ConflictError('仅失败或中断任务可重试')
            conn.execute('UPDATE jobs SET attempts=attempts+1 WHERE id=?', (str(job_id),))
            return self._update(conn, job_id, status='queued', step='waiting_connection', progress=0, error=None)

    def cancel(self, job_id):
        """Request cancellation under the same lock used by claim/stage writes."""
        with self._connection() as conn:
            conn.execute('BEGIN IMMEDIATE')
            row = self._get(conn, job_id)
            status = row['status']
            if status in ('cancelling', 'cancelled'):
                return row
            if status == 'queued':
                return self._update(conn, job_id, status='cancelled', step='cancelled', error=None)
            if status in ('running', 'downloading'):
                return self._update(conn, job_id, status='cancelling', step='cancellation_requested', error=None)
            if status == 'organizing':
                raise ConflictError('任务已进入不可安全中断的原子整理发布阶段')
            raise ConflictError('当前任务状态不允许取消: ' + status)

    def finish_cancel(self, job_id):
        """Commit terminal cancellation after the runtime operation drains."""
        with self._connection() as conn:
            conn.execute('BEGIN IMMEDIATE')
            row = self._get(conn, job_id)
            if row['status'] == 'cancelled':
                return row
            if row['status'] != 'cancelling':
                raise ConflictError('任务不在取消中')
            return self._update(conn, job_id, status='cancelled', step='cancelled', error=None)

    def recover_interrupted(self):
        with self._connection() as conn:
            conn.execute('BEGIN IMMEDIATE')
            ids = [r['id'] for r in conn.execute("SELECT id FROM jobs WHERE status=?", ('cancelling',))]
            for job_id in ids:
                self._update(conn, job_id, status='cancelled', step='cancelled_after_restart', error=None)
            ids = [r['id'] for r in conn.execute('SELECT id FROM jobs WHERE status IN (?,?,?)', ACTIVE)]
            for job_id in ids:
                self._update(conn, job_id, status='interrupted', step='interrupted', error='进程中断，任务未完成；可安全重试')
            return len(ids)

    def stats(self):
        with self._connection() as conn:
            counts = {status: 0 for status in STATUSES}
            counts.update({row['status']: row['count'] for row in conn.execute('SELECT status,count(*) AS count FROM jobs GROUP BY status')})
            counts['total'] = sum(counts.values())
            counts['active'] = sum(counts[s] for s in ACTIVE) + counts['cancelling']
            return counts

    def log(self, level, message=None, job_id=None):
        if message is None:
            message, level = level, 'info'
        level = str(level).lower()
        if level not in ('trace', 'debug', 'info', 'warning', 'error', 'critical'):
            raise ValidationError('无效日志等级')
        with self._connection() as conn:
            self._event(conn, level, message, job_id)

    def events(self, limit=100, offset=0, since=None):
        pagination(limit, offset)
        clause, params = '', ()
        if since is not None:
            if isinstance(since, int) or str(since).isdigit():
                clause, params = ' WHERE id>?', (int(since),)
            else:
                clause, params = ' WHERE time>?', (str(since),)
        with self._connection() as conn:
            total = conn.execute('SELECT count(*) FROM events' + clause, params).fetchone()[0]
            rows = conn.execute('SELECT * FROM events' + clause + ' ORDER BY id DESC LIMIT ? OFFSET ?', (*params, limit, offset))
            events = []
            for row in rows:
                event = dict(row)
                event['message'] = self._clean(event['message'])
                events.append(event)
            return {'events': events, 'total': total}

    def _set_cursor(self, conn, channel_id, cursor, allow_rewind=False):
        if isinstance(cursor, bool) or not isinstance(cursor, int) or cursor < 0 or cursor >= 2**63:
            raise ValidationError('cursor 必须是非负 64 位整数')
        row = conn.execute('SELECT cursor FROM cursors WHERE channel_id=?', (str(channel_id),)).fetchone()
        cursor = cursor if allow_rewind or row is None else max(row[0], cursor)
        conn.execute('INSERT INTO cursors(channel_id,cursor,updated_at) VALUES(?,?,?) '
                     'ON CONFLICT(channel_id) DO UPDATE SET cursor=excluded.cursor,updated_at=excluded.updated_at',
                     (str(channel_id), cursor, now()))
        return cursor

    def get_cursor(self, channel_id, default=0):
        with self._connection() as conn:
            row = conn.execute('SELECT cursor FROM cursors WHERE channel_id=?', (str(channel_id),)).fetchone()
            return row[0] if row else default

    def set_cursor(self, channel_id, cursor, allow_rewind=False):
        with self._connection() as conn:
            conn.execute('BEGIN IMMEDIATE')
            return self._set_cursor(conn, channel_id, cursor, allow_rewind)

    def persist_jobs_and_cursor(self, channel_id, records, cursor):
        if not isinstance(records, list):
            raise ValidationError('records 必须是数组')
        with self._connection() as conn:
            conn.execute('BEGIN IMMEDIATE')
            rows = []
            for record in records:
                if not isinstance(record, Mapping) or 'kind' not in record:
                    raise ValidationError('record 必须是含 kind 的对象')
                spec = dict(record)
                spec.setdefault('channel_id', channel_id)
                rows.append(self._enqueue(conn, **spec))
            self._set_cursor(conn, channel_id, cursor)
            return rows

    def update_archive_reactions(self, job_id, item_index, *, expected_chat_id,
                                 expected_message_id, source_updates):
        """Persist a reaction snapshot only while the completed archive source is unchanged."""
        if not isinstance(source_updates, Mapping):
            raise ValidationError('source_updates 必须是对象')
        allowed = {'reaction_counts', 'reaction_counts_checked_at', 'chat_title', 'source_url', 'chat_type'}
        if set(source_updates) - allowed:
            raise ValidationError('reaction 更新包含不支持的字段')
        with self._connection() as conn:
            conn.execute('BEGIN IMMEDIATE')
            job = self._get(conn, job_id)
            result = job.get('result')
            items = result.get('items') if isinstance(result, dict) else None
            if (job.get('status') != 'completed' or not isinstance(items, list)
                    or type(item_index) is not int or not 0 <= item_index < len(items)
                    or not isinstance(items[item_index], dict) or items[item_index].get('archive_deleted')):
                raise NotFoundError('归档作品不存在或已删除')
            source = result.get('source') if isinstance(result.get('source'), dict) else None
            if source is None:
                source = dict(job.get('source') or {})
            if (str(source.get('chat_id')) != str(expected_chat_id)
                    or str(source.get('message_id')) != str(expected_message_id)):
                raise ConflictError('归档来源消息已变化，请重新读取后再刷新')
            source.update(dict(source_updates))
            result['source'] = source
            conn.execute('UPDATE jobs SET result=?,updated_at=? WHERE id=?',
                         (encode(result), now(), str(job_id)))
            return self._get(conn, job_id)

    def sync_archive_result(self, job_id, committed):
        """Repair the index/SQLite commit gap, retaining stable item offsets."""
        with self._connection() as conn:
            conn.execute('BEGIN IMMEDIATE')
            job = self._get(conn, job_id)
            if job['status'] != 'completed':
                raise ConflictError('仅已完成归档可同步提交结果')
            old = job.get('result')
            if not isinstance(old, dict) or not isinstance(old.get('items'), list):
                raise ConflictError('归档任务缺少真实引擎结果')
            if (job.get('plugin_id') not in (None, committed['plugin_id']) or
                    committed['plugin_version'] < old.get('plugin_version', 1)):
                raise ConflictError('归档规则身份或版本已变化')
            result = stable_archive_result(old, committed)
            if result != old:
                conn.execute('UPDATE jobs SET result=?,plugin_version=?,updated_at=? WHERE id=?',
                             (encode(result), encode(committed['plugin_version']), now(), str(job_id)))
            return self._get(conn, job_id)

    def mark_archive_deleted(self, reference, item_index, revision):
        """Preserve stable item offsets and history; mark every duplicate audit row.

        Called after the engine's durable commit. If interrupted before this SQL
        transaction, the authoritative engine tombstone still prevents revival.
        """
        from organizer.engine import _source_key
        selected = reference['items'][item_index]
        identity = _source_key(reference['plugin_id'], reference['source'])
        count = 0
        with self._connection() as conn:
            conn.execute('BEGIN IMMEDIATE')
            rows = list(conn.execute("SELECT id,result FROM jobs WHERE result IS NOT NULL"))
            for row in rows:
                result = json.loads(row['result'])
                if not isinstance(result, dict) or not isinstance(result.get('items'), list):
                    continue
                try:
                    if _source_key(result['plugin_id'], result['source']) != identity:
                        continue
                except (KeyError, TypeError, ValueError, AttributeError):
                    continue
                changed = False
                for item in result['items']:
                    if (isinstance(item, dict) and item.get('key') == selected.get('key') and
                            item.get('directory') == selected.get('directory')):
                        if not item.get('archive_deleted'):
                            item['archive_deleted'] = now()
                            item['deletion_revision'] = revision
                            changed = True
                if changed:
                    conn.execute('UPDATE jobs SET result=?,updated_at=? WHERE id=?',
                                 (encode(result), now(), row['id']))
                    self._event(conn, 'info', '归档作品已删除（保留任务审计）', row['id'])
                    count += 1
        return count

    def get_state(self, key, default=None) -> Any:
        with self._connection() as conn:
            row = conn.execute('SELECT value FROM control_state WHERE key=?', (str(key),)).fetchone()
            return json.loads(row[0]) if row else default

    def set_state(self, key, value):
        with self._connection() as conn:
            conn.execute('INSERT INTO control_state(key,value) VALUES(?,?) '
                         'ON CONFLICT(key) DO UPDATE SET value=excluded.value', (str(key), encode(value)))
