"""Durable, bounded plugin collection actions, separate from the download queue."""
import contextlib
from datetime import datetime, timezone, timedelta
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import threading
import time

from .errors import ConflictError, NotFoundError, UnavailableError, ValidationError
from . import archive_query

ACTIVE = ('queued', 'running', 'waiting_rate_limit')
TERMINAL = ('completed', 'partial', 'failed', 'cancelled', 'interrupted')
MAX_TARGETS = 50000


def now():
    return datetime.now(timezone.utc).isoformat(timespec='milliseconds')


class ArchiveActions:
    def __init__(self, service):
        self.service = service
        self.path = service.state_dir / 'archive-actions.sqlite3'
        self.lock_path = service.state_dir / 'archive-actions.lock'
        self._mutex = threading.Lock()

        self._thread = None
        for path in (self.path, self.lock_path):
            fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
            os.fchmod(fd, 0o600)
            os.close(fd)
        with self.connection() as db:
            db.execute('CREATE TABLE IF NOT EXISTS actions (id TEXT PRIMARY KEY, package_id TEXT NOT NULL, action TEXT NOT NULL, request_id TEXT UNIQUE NOT NULL, state TEXT NOT NULL, data TEXT NOT NULL)')
        self.recover()

    @contextlib.contextmanager
    def connection(self):
        db = sqlite3.connect(self.path, timeout=15)
        db.row_factory = sqlite3.Row
        try:
            db.execute('PRAGMA busy_timeout=15000')
            db.execute('PRAGMA synchronous=FULL')
            with db:
                yield db
        finally:
            db.close()

    def recover(self):
        with self.lock_path.open('a') as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return
            with self.connection() as db:
                for row in db.execute("SELECT id,data FROM actions WHERE state IN ('queued','running','waiting_rate_limit')"):
                    data = json.loads(row['data'])
                    data.update(status='interrupted', updated_at=now(), message='服务重启中断；保留已完成结果，未自动重发')
                    db.execute('UPDATE actions SET state=?,data=? WHERE id=?', ('interrupted', json.dumps(data, ensure_ascii=False), row['id']))

    def descriptor(self, owner, action):
        caps = archive_query.capabilities(self.service)
        selected = next((x for x in caps['actions'] if x['plugin_id'] == owner and x['local_id'] == action), None)
        if selected is None:
            raise ValidationError('插件功能不存在或当前不可用')
        return selected

    def targets(self, owner):
        values = [x for x in self.service._archive_entries() if x.get('plugin_id') == owner]
        if len(values) > MAX_TARGETS:
            raise ValidationError('单次插件功能最多处理 50000 件作品')
        return sorted(values, key=lambda x: x['archive_id'])

    @staticmethod
    def revision(entries):
        keys = [[x['archive_id'], x['job_id'], x['index'], x.get('plugin_id'), x.get('source_id'), x.get('source_message_id')]
                for x in entries]
        return hashlib.sha256(json.dumps(keys, sort_keys=True, separators=(',', ':')).encode()).hexdigest()

    def preview(self, owner, action):
        spec = self.descriptor(owner, action)
        entries = self.targets(owner)
        return {'plugin_id': owner, 'action': action, 'label': spec['label'], 'scope': 'plugin_all',
                'total': len(entries), 'expected_revision': self.revision(entries),
                'message': '该插件的全部归档作品（不受页面筛选与分页限制）；不重新下载媒体，规则更新时按最新版本重新规划'}

    def get(self, identifier, *, private=False):
        if not isinstance(identifier, str) or not re.fullmatch(r'[0-9a-f]{32}', identifier):
            raise NotFoundError('插件功能任务不存在')
        self.recover()
        with self.connection() as db:
            row = db.execute('SELECT data FROM actions WHERE id=?', (identifier,)).fetchone()
        if row is None:
            raise NotFoundError('插件功能任务不存在')
        value = json.loads(row['data'])
        if not private:
            value.pop('targets', None)
        return value

    def list(self):
        self.recover()
        with self.connection() as db:
            rows = db.execute('SELECT id FROM actions ORDER BY rowid DESC LIMIT 20').fetchall()
        return {'tasks': [self.get(x['id']) for x in rows]}

    def save(self, data):
        data['updated_at'] = now()
        with self.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            old = db.execute('SELECT data FROM actions WHERE id=?', (data['id'],)).fetchone()
            if old:
                data['cancel_requested'] = json.loads(old['data']).get('cancel_requested', False)
            db.execute('UPDATE actions SET state=?,data=? WHERE id=?',
                       (data['status'], json.dumps(data, ensure_ascii=False, allow_nan=False), data['id']))

    def cancelled(self, identifier):
        with self.connection() as db:
            row = db.execute('SELECT data FROM actions WHERE id=?', (identifier,)).fetchone()
        return row is None or json.loads(row['data']).get('cancel_requested', False)

    def wait(self, identifier, delay):
        until = time.monotonic() + delay
        while not self.cancelled(identifier):
            remaining = until - time.monotonic()
            if remaining <= 0:
                return False
            time.sleep(min(0.25, remaining))
        return True

    def start(self, owner, action, body):
        if not isinstance(body, dict) or set(body) != {'scope', 'confirm', 'expected_revision', 'request_id'}:
            raise ValidationError('插件功能需 scope/confirm/expected_revision/request_id，不接受路径或任意参数')
        if body['scope'] != 'plugin_all' or body['confirm'] is not True:
            raise ValidationError('需明确确认该插件全部归档作品')
        request_id = body['request_id']
        if not isinstance(request_id, str) or not re.fullmatch(r'[0-9a-f]{32}', request_id):
            raise ValidationError('request_id 必须是 32 位随机十六进制标识')
        if not isinstance(body['expected_revision'], str) or not re.fullmatch(r'[0-9a-f]{64}', body['expected_revision']):
            raise ValidationError('无效范围 revision')
        self.descriptor(owner, action)
        entries = self.targets(owner)
        with self._mutex:
            lock = self.lock_path.open('a')
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                lock.close()
                with self.connection() as db:
                    old = db.execute('SELECT id,package_id,action FROM actions WHERE request_id=?', (request_id,)).fetchone()
                if old is not None and old['package_id'] == owner and old['action'] == action:
                    return self.get(old['id'])
                raise ConflictError('已有插件批量任务运行，请等待完成或取消')
            try:
                with self.connection() as db:
                    old = db.execute('SELECT id,package_id,action FROM actions WHERE request_id=?', (request_id,)).fetchone()
                if old:
                    if old['package_id'] != owner or old['action'] != action:
                        raise ConflictError('request_id 已用于其他插件功能')
                    lock.close()
                    return self.get(old['id'])
                with self.connection() as db:
                    db.execute('BEGIN IMMEDIATE')
                    if self.revision(entries) != body['expected_revision']:
                        raise ConflictError('归档范围已变化，请重新预览并确认数量')
                    data = {'id': request_id, 'plugin_id': owner, 'action': action, 'scope': 'plugin_all',
                            'status': 'queued', 'total': len(entries), 'processed': 0, 'succeeded': 0,
                            'failed': 0, 'unavailable': 0, 'created_at': now(), 'updated_at': now(),
                            'message': '等待执行', 'errors': [], 'retry_at': None, 'cancel_requested': False,
                            'targets': [{'archive_id': x['archive_id'], 'job_id': x['job_id'], 'index': x['index']} for x in entries]}
                    db.execute('INSERT INTO actions VALUES (?,?,?,?,?,?)',
                               (request_id, owner, action, request_id, data['status'], json.dumps(data, ensure_ascii=False)))

                self._thread = threading.Thread(target=self._run, args=(request_id, entries, lock), name='archive-plugin-action', daemon=True)
                self._thread.start()
                return self.get(request_id)
            except BaseException:
                lock.close()
                raise

    def cancel(self, identifier):
        self.get(identifier)
        with self.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT data FROM actions WHERE id=?', (identifier,)).fetchone()
            value = json.loads(row['data'])
            if value['status'] in ACTIVE:
                value.update(cancel_requested=True, updated_at=now(), message='已请求取消，等待当前作品安全读回')
                db.execute('UPDATE actions SET data=? WHERE id=?', (json.dumps(value, ensure_ascii=False), identifier))
        return self.get(identifier)

    def _run(self, identifier, entries, lock):
        data = self.get(identifier, private=True)
        cache = {}  # Operation-local provider cache; never accepted from the client.
        try:
            cache['_rule_versions'] = {rule_id: self.service._plugin(rule_id)['version']
                                       for rule_id in {entry.get('rule_id') for entry in entries} if rule_id}
            data.update(status='running', message='正在处理', retry_at=None)
            self.save(data)
            for entry in entries:
                if self.cancelled(identifier):
                    data.update(status='cancelled', message='已取消；已成功更新的数据保留')
                    break
                outcome = 'failed'
                for attempt in range(3):
                    try:
                        self.descriptor(data['plugin_id'], data['action'])
                        candidates = self.service._archive_entries(jobs=[self.service.jobs.get(entry['job_id'])])
                        current = next((x for x in candidates if x['archive_id'] == entry['archive_id']), None)
                        if current is None:
                            raise NotFoundError('归档作品不存在或已删除')
                        if (current.get('plugin_id') != data['plugin_id'] or current['job_id'] != entry['job_id'] or current['index'] != entry['index']):
                            raise ConflictError('归档身份或归属已变化，未执行')
                        if not current.get('plugin_actions_supported'):
                            raise UnavailableError('作品展示 schema 或插件功能不可用')
                        package = self.service.packages.get(data['plugin_id'])
                        callback = getattr(package.hooks, 'archive_batch_item', None)
                        result = callback(self.service, current, data['action'], cache)
                        if not isinstance(result, dict) or result.get('status') not in ('succeeded', 'unavailable', 'failed'):
                            raise UnavailableError('插件功能返回格式无效')
                        outcome = result['status']
                        break
                    except Exception as exc:
                        delay = getattr(exc, 'retry_after', None)
                        if type(delay) in (int, float) and 0 < delay <= 86400 and attempt < 2:
                            data.update(status='waiting_rate_limit', message='远端限流，等待后重试',
                                        retry_at=(datetime.now(timezone.utc) + timedelta(seconds=delay)).isoformat())
                            self.save(data)
                            if self.wait(identifier, delay):
                                break
                            data.update(status='running', retry_at=None, message='正在处理')
                            self.save(data)
                            continue
                        outcome = 'unavailable' if isinstance(exc, (UnavailableError, NotFoundError)) else 'failed'
                        if len(data['errors']) < 100:
                            data['errors'].append({'archive_id': entry['archive_id'], 'error': type(exc).__name__})
                        break
                if outcome != 'succeeded' and not any(x['archive_id'] == entry['archive_id'] for x in data['errors']) and len(data['errors']) < 100:
                    data['errors'].append({'archive_id': entry['archive_id'], 'error': outcome})
                data[outcome] += 1
                data['processed'] += 1
                self.save(data)
                # A modest per-work pace also prevents a single action flooding the account.
                if self.wait(identifier, 0.25):
                    data.update(status='cancelled', message='已取消；已成功更新的数据保留')
                    break
            else:
                data.update(status='partial' if data['failed'] or data['unavailable'] else 'completed',
                            message='已完成，部分作品未更新' if data['failed'] or data['unavailable'] else '全部作品已处理并读回确认')
        except Exception as exc:
            data.update(status='failed', message='插件功能中止：' + type(exc).__name__)
        finally:
            data['retry_at'] = None
            try:
                self.save(data)
            finally:
                lock.close()
