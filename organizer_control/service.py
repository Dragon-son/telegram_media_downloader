"""Management orchestration independent from Flask and Telegram client imports."""
import inspect
import re
import uuid
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from .archives import deletion_status, deletion_target, manifest_item, poster_bytes
from .auth import AuthStore
from .config import ConfigStore, RATING_OPTIONS
from .errors import ConflictError, NotFoundError, UnavailableError, ValidationError
from .jobs import JobStore, pagination
from .persistence import redact, sanitize
from .runtime import _with_binding


def _object(value, name='请求'):
    if not isinstance(value, Mapping):
        raise ValidationError(name + ' 必须是 JSON 对象')


def _text(value, name, maximum=65536, empty=False):
    if not isinstance(value, str) or len(value.encode('utf-8')) > maximum or '\x00' in value or (not empty and not value.strip()):
        raise ValidationError(name + ' 必须是有效字符串')
    return value


def _source_message_link(source):
    value = source.get('source_url')
    if isinstance(value, str):
        try:
            url = urlsplit(value)
            if (url.scheme in ('https', 'http') and url.hostname in ('t.me', 'telegram.me')
                    and not url.username and not url.password and not url.port and url.path.startswith('/')
                    and '?' not in url.path and '#' not in url.path):
                return urlunsplit(('https', 't.me', url.path, '', ''))
        except ValueError:
            pass
    chat_id, message_id = source.get('chat_id'), source.get('message_id')
    match = re.fullmatch(r'-100([0-9]+)', str(chat_id))
    if match and type(message_id) is int and message_id > 0:
        return 'https://t.me/c/{}/{}'.format(match.group(1), message_id)
    return None


def plugin_id(value):
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,63}', value):
        raise ValidationError('无效插件 id')
    return value


def filename(value):
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,119}\.py', value):
        raise ValidationError('filename 必须是安全的 .py 文件名（不能含路径）')
    return value


def _sync(value):
    if inspect.isawaitable(value):
        close = getattr(value, 'close', None)
        if close:
            close()
        raise UnavailableError('Runtime HTTP 适配方法必须同步提交到已有事件循环')
    return value


class ManagementService:
    def __init__(self, config, engine: Any = None, jobs=None, runtime=None, state_dir=None):
        self.config = config if isinstance(config, ConfigStore) else ConfigStore(config)
        self.state_dir = Path(state_dir or (jobs.path.parent if jobs is not None else self.config.state_dir / 'organizer-state')).absolute()
        self.state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.engine = engine
        self.jobs = jobs or JobStore(self.state_dir / 'jobs.sqlite3')
        self.jobs.secrets_provider = self.config.secret_values
        self.runtime = runtime
        self.auth = AuthStore(self.state_dir, self.config)

    def safe(self, value) -> Any:
        secrets = self.config.secret_values()
        def clean(item):
            if isinstance(item, dict):
                return {k: clean(v) for k, v in item.items()}
            if isinstance(item, list):
                return [clean(v) for v in item]
            return sanitize(item, secrets) if isinstance(item, str) else item
        return clean(redact(value))

    def runtime_status(self) -> dict:
        if self.runtime is None:
            return {'connected': False, 'mode': 'offline', 'listening': False, 'active_listeners': 0,
                    'message': '离线管理模式：未连接 Telegram；历史任务仅持久排队等待连接'}
        try:
            value = _sync(self.runtime.status())
            _object(value, 'runtime.status')
            result = dict(value)
            result['connected'] = value.get('connected') is True
            result.setdefault('mode', 'telegram' if result['connected'] else 'disconnected')
            if result['mode'] == 'offline':
                result['connected'] = False
            if not result['connected']:
                result['listening'], result['active_listeners'] = False, 0
            return self.safe(result)
        except Exception as exc:
            return {'connected': False, 'mode': 'disconnected', 'listening': False, 'active_listeners': 0,
                    'error': sanitize(str(exc), self.config.secret_values())}

    def status(self):
        runtime = self.runtime_status()
        try:
            state = self.downloads()['download_state']
        except Exception as exc:
            state = 'unavailable'
            runtime['download_error'] = sanitize(str(exc), self.config.secret_values())
        return {'runtime': runtime, 'stats': self.jobs.stats(),
                'download_state': state}

    def _plugins(self):
        if self.engine is None or getattr(self.engine, 'plugins', None) is None:
            raise UnavailableError('整理引擎尚未安装或初始化；未生成模拟插件响应')
        return self.engine.plugins

    def _deleted(self):
        return self.jobs.get_state('deleted_plugins', [])

    def _plugin(self, identifier) -> dict:
        plugin_id(identifier)
        if identifier in self._deleted():
            raise NotFoundError('插件已删除')
        try:
            return self._plugins().get(identifier)
        except KeyError as exc:
            raise NotFoundError('插件不存在') from exc

    def plugins(self):
        deleted = self._deleted()
        return [{k: v for k, v in p.items() if k not in ('code', 'history')} for p in self._plugins().list() if p['id'] not in deleted]

    def get_plugin(self, identifier):
        return self._plugin(identifier)

    def validate_plugin(self, code):
        _text(code, 'code', empty=True)
        result = self._plugins().validate(code)
        if not isinstance(result, dict) or not isinstance(result.get('valid'), bool):
            raise UnavailableError('引擎 validate 返回格式不符合合同')
        return result

    def _checked_code(self, code):
        result = self.validate_plugin(code)
        if not result['valid']:
            raise ValidationError('插件验证失败：' + '; '.join(str(e) for e in result.get('errors', [])))
        return code

    def create_plugin(self, spec):
        _object(spec)
        identifier = plugin_id(spec.get('id'))
        name = _text(spec.get('name'), 'name', 512)
        file_name = filename(spec.get('filename'))
        code = self._checked_code(spec.get('code'))
        if identifier in self._deleted():
            raise ConflictError('该稳定 id 已软删除；请为新插件使用新 id')
        if any(p['id'] == identifier for p in self.plugins()):
            raise ConflictError('插件 id 已存在')
        self._plugins().create(identifier, name, file_name, code)
        result = self._plugin(identifier)
        self.jobs.log('info', '创建插件 ' + identifier)
        return result

    def update_plugin(self, identifier, spec):
        _object(spec)
        self._plugin(identifier)
        code = self._checked_code(spec.get('code'))
        name = _text(spec['name'], 'name', 512) if 'name' in spec else None
        file_name = filename(spec['filename']) if 'filename' in spec else None
        expected = spec.get('expected_version', spec.get('version'))
        if expected is not None and (type(expected) is not int or expected < 1):
            raise ValidationError('expected_version 必须是正整数')
        self._plugins().update(identifier, code, name=name, filename=file_name, expected_version=expected)
        result = self._plugin(identifier)
        self.jobs.log('info', '更新插件 ' + identifier)
        return result

    def rename_plugin(self, identifier, spec):
        _object(spec)
        self._plugin(identifier)
        name = _text(spec.get('name'), 'name', 512)
        file_name = filename(spec['filename']) if spec.get('filename') is not None else None
        self._plugins().rename(identifier, name, filename=file_name)
        result = self._plugin(identifier)
        self.jobs.log('info', '重命名插件 ' + identifier)
        return result

    def rollback_plugin(self, identifier, version):
        self._plugin(identifier)
        if type(version) is not int or version < 1:
            raise ValidationError('version 必须是正整数')
        self._plugins().rollback(identifier, version)
        result = self._plugin(identifier)
        self.jobs.log('info', '回滚插件 ' + identifier + '，目标版本 ' + str(version))
        return result

    def _all_jobs(self, status=None):
        offset = 0
        while True:
            batch = self.jobs.list(status=status, limit=1000, offset=offset)
            yield from batch['jobs']
            offset += len(batch['jobs'])
            if offset >= batch['total'] or not batch['jobs']:
                break

    def delete_plugin(self, identifier):
        self._plugin(identifier)
        if any(c.get('organizer') == identifier for c in self.config.channels()):
            raise ConflictError('仍有频道引用此插件，请先解除关联')
        if any(j.get('plugin_id') == identifier and j['status'] in ('queued', 'running', 'downloading', 'organizing', 'cancelling', 'interrupted', 'failed') for j in self._all_jobs()):
            raise ConflictError('仍有可执行/可重试任务引用此插件')
        # Engine contract has no delete method. A durable tombstone retains immutable queued/history versions.
        deleted = self._deleted()
        deleted.append(identifier)
        self.jobs.set_state('deleted_plugins', deleted)
        if identifier not in self._deleted():
            raise UnavailableError('插件删除状态未持久化')
        self.jobs.log('info', '软删除插件 ' + identifier + '（保留版本审计）')

    def preview(self, identifier, body):
        self._plugin(identifier)
        _object(body)
        if 'code' in body:
            raise ValidationError('当前引擎未提供安全的未保存脚本预览；请先验证并保存')
        message = body.get('message', body)
        _object(message, 'message')
        allowed = ('chat_id', 'chat_title', 'message_id', 'media_group_id', 'caption', 'date', 'source_url', 'media')
        payload = {k: message[k] for k in allowed if k in message}
        _text(payload.get('caption', ''), 'caption', 65536, empty=True)
        media = payload.get('media', [])
        if not isinstance(media, list) or len(media) > 100:
            raise ValidationError('media 必须是有限媒体数组')
        normalized = []
        for item in media:
            _object(item, 'media item')
            if not isinstance(item.get('id'), (str, int)) or isinstance(item.get('id'), bool):
                raise ValidationError('媒体 id 必须是字符串/整数')
            normalized.append({k: (str(item[k]) if k == 'id' else item[k]) for k in
                               ('id', 'type', 'file_name', 'mime_type', 'size') if k in item})
        payload['media'] = normalized
        options = body.get('options', {})
        _object(options, 'options')
        # Never pass credentials, session objects, raw unsaved code or arbitrary filesystem roots into scripts.
        if 'rating' in options:
            if not isinstance(options['rating'], str) or options['rating'] not in RATING_OPTIONS:
                raise ValidationError('无效 Emby 评级')
        safe_options = {k: options[k] for k in ('plugin_version', 'authors', 'rating') if k in options}
        return self.engine.preview(identifier, payload, options=safe_options)

    def save_channel(self, patch, identifier=None, revision=None):
        _object(patch)
        if patch.get('organizer'):
            try:
                self._plugin(patch['organizer'])
            except NotFoundError as exc:
                raise ValidationError('指定的整理插件不存在') from exc
        result = self.config.save_channel(patch, identifier, revision)
        # Read the exact target back rather than trusting a successful write alone.
        result = next(c for c in self.config.channels() if c['id'] == result['id'])
        self.jobs.log('info', '保存频道 ' + result['id'])
        return result

    def delete_channel(self, identifier, revision=None):
        self.config.delete_channel(identifier, revision)
        if any(c['id'] == identifier for c in self.config.channels()):
            raise UnavailableError('频道删除未持久化')
        self.jobs.log('info', '删除监听配置 ' + identifier + '（归档不受影响）')

    def _backfill_spec(self, spec):
        _object(spec)
        unknown = set(spec) - {'start_id', 'end_id', 'limit', 'date_start', 'date_end'}
        if unknown:
            raise ValidationError('不支持的历史范围字段: ' + ', '.join(sorted(unknown)))
        result = dict(spec)
        result.setdefault('limit', 1000)
        for key in ('start_id', 'end_id', 'limit'):
            if key in result and (result[key] is not None or key == 'limit'):
                if type(result[key]) is not int or not 1 <= result[key] < 2**63:
                    raise ValidationError(key + ' 必须是正 64 位整数')
        if result['limit'] > 10000:
            raise ValidationError('历史 limit 上限为 10000')
        if result.get('start_id') is not None and result.get('end_id') is not None and result['start_id'] > result['end_id']:
            raise ValidationError('start_id 不能大于 end_id')
        dates = {}
        for key in ('date_start', 'date_end'):
            value = result.get(key)
            if value is not None and value != '':
                try:
                    if not isinstance(value, str) or len(value) > 64:
                        raise ValueError('invalid date')
                    date = datetime.fromisoformat(value.replace('Z', '+00:00'))
                    dates[key] = date.replace(tzinfo=timezone.utc) if date.tzinfo is None else date
                except ValueError as exc:
                    raise ValidationError(key + ' 必须是 ISO 日期/时间') from exc
        if len(dates) == 2 and dates['date_start'] > dates['date_end']:
            raise ValidationError('date_start 不能晚于 date_end')
        if not dates and all(result.get(key) is None for key in ('start_id', 'end_id')):
            raise ValidationError('至少填写一项有效消息 ID 或日期边界')
        return result

    def backfill(self, identifier, spec):
        spec = self._backfill_spec(spec)
        channel = next((c for c in self.config.channels() if c['id'] == identifier), None)
        if channel is None:
            raise NotFoundError('频道不存在')
        if not channel['enabled']:
            raise ConflictError('频道已禁用，请先启用再执行历史任务')
        # The HTTP service may be offline: pin any durable mapping without a client.
        channel = _with_binding(channel, self.jobs)
        selected = self._plugin(channel['organizer']) if channel.get('organizer') else None
        source = {'chat_id': channel['chat_id']}
        payload = dict(spec, channel=channel, waiting_for_connection=not self.runtime_status()['connected'])
        if 'source_reference' in channel:
            source['source_reference'] = channel['source_reference']
            payload['source_binding'] = dict(source)
        # Preserve independent submissions; message-source dedupe ignores ranges.
        row = self.jobs.enqueue('backfill', identifier, payload, source=source, snapshot=channel,
                                dedupe_key=uuid.uuid4().hex,
                                plugin_id=channel.get('organizer') or None,
                                plugin_version=selected['version'] if selected else None,
                                step='queued' if self.runtime_status()['connected'] else 'waiting_connection')
        # Worker polling is the correctness path; optional wake-up must not enqueue a second history job.
        self._wake()
        return self.jobs.get(row['id'])

    def _wake(self):
        callback = getattr(self.runtime, 'wake', None) if self.runtime else None
        if callback:
            try:
                _sync(callback())
            except Exception as exc:
                self.jobs.log('warning', '任务已保存，但运行时唤醒失败: ' + str(exc))

    def list_jobs(self, status=None, limit=100, offset=0, *, group_by=None):
        """Keep the default flat contract; group complete history only on request."""
        if group_by not in (None, 'message'):
            raise ValidationError('无效 group_by 过滤条件')
        callback = self.jobs.list_grouped if group_by == 'message' else self.jobs.list
        return callback(status=status, limit=limit, offset=offset)

    def cancel_job(self, job_id):
        row = self.jobs.cancel(job_id)
        signal = getattr(self.runtime, 'request_cancel', None) if self.runtime else None
        if row['status'] == 'cancelling' and callable(signal):
            try:
                _sync(signal(row['id']))
            except Exception as exc:
                self.jobs.log('warning', '取消请求已持久保存，但运行时唤醒失败: ' + str(exc))
        self._wake()
        return self.jobs.get(row['id'])

    def finish_cancel(self, job_id):
        return self.jobs.finish_cancel(job_id)

    def retry(self, job_id):
        row = self.jobs.retry(job_id)
        self._wake()
        return self.jobs.get(row['id'])

    def downloads(self):
        runtime = self.runtime_status()
        desired = self.jobs.get_state('download_state', 'continue')
        if self.runtime is None or runtime['mode'] == 'offline':
            return {'downloads': [], 'message_groups': [], 'message_groups_context': {'offline': True},
                    'download_speed': 0, 'upload_speed': 0,
                    'download_state': 'offline', 'desired_state': desired, 'runtime': runtime}
        callback = getattr(self.runtime, 'downloads', None)
        if callback is None:
            raise UnavailableError('注入的 runtime 未提供 downloads()')
        value = _sync(callback())
        _object(value, 'runtime.downloads')
        if not isinstance(value.get('downloads'), list):
            raise UnavailableError('runtime.downloads 返回格式不符合合同')
        result = dict(value)
        result.setdefault('download_speed', 0)
        result.setdefault('upload_speed', 0)
        result.setdefault('download_state', result.get('state', 'disconnected' if not runtime['connected'] else 'unknown'))
        result['runtime'], result['desired_state'] = runtime, desired
        return self.safe(result)

    def set_download_state(self, state):
        if state not in ('pause', 'continue'):
            raise ValidationError('state 必须是 pause 或 continue')
        runtime = self.runtime_status()
        applied = False
        if self.runtime is not None and runtime['connected']:
            callback = getattr(self.runtime, 'set_download_state', None)
            if callback is None:
                raise UnavailableError('runtime 不支持下载状态控制')
            _sync(callback(state))
            applied = self.downloads().get('download_state') == state
        self.jobs.set_state('download_state', state)
        saved = self.jobs.get_state('download_state')
        self.jobs.log('info', '下载期望状态: ' + state + ('（已应用）' if applied else '（离线/未确认应用，仅持久保存）'))
        return {'state': saved, 'download_state': self.downloads()['download_state'], 'applied': applied,
                'runtime': runtime, 'message': '已应用到实际下载运行时' if applied else '已保存期望状态；等待连接后由运行时应用'}

    def archives(self, limit=None, offset=0):
        pagination(limit if limit is not None else 1000, offset)
        config, entries, seen = self.config.read(), [], set()
        for job in self._all_jobs('completed'):
            result = job.get('result') or {}
            if not isinstance(result, dict) or not isinstance(result.get('items', []), list):
                continue
            for index, item in enumerate(result.get('items') or []):
                if not isinstance(item, dict) or item.get('archive_deleted'):
                    continue
                # Recovery must run even when the last item is quarantined or
                # already committed away: neither case has a readable manifest.
                deletion = deletion_status(self.engine, job, index, config)
                if not deletion.pop('present', True):
                    revision = deletion.get('deletion_revision')
                    if revision:
                        self.jobs.mark_archive_deleted(result, index, revision)
                    continue
                try:
                    manifest_item(job, index, config)
                except NotFoundError:
                    continue
                if item['directory'] in seen:
                    continue
                seen.add(item['directory'])
                entry = {k: item.get(k, '') for k in ('title', 'author', 'plot', 'directory')}
                # The rule/plugin owns presentation and item layout. Expose its
                # stable owner and bounded provider metadata without exposing
                # local file inventories or client-supplied paths.
                plugin_id = result.get('plugin_id')
                if not isinstance(plugin_id, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,63}', plugin_id):
                    # All pre-provider archive rows in this single-plugin
                    # installation were produced by Emby.
                    plugin_id = 'emby'
                plugin_data = item.get('metadata', {})
                source = result.get('source') if isinstance(result.get('source'), dict) else {}
                job_source = job.get('source') if isinstance(job.get('source'), dict) else {}
                message_source = {**job_source, **source}
                source_chat_title = message_source.get('chat_title')
                if not isinstance(source_chat_title, str) or not source_chat_title.strip():
                    source_chat_title = str(message_source.get('chat_id') or '')
                entry.update(job_id=job['id'], index=index,
                             poster_url='/api/organizer/archives/{}/{}/poster'.format(job['id'], index),
                             plugin_id=plugin_id,
                             plugin_version=result.get('plugin_version'),
                             plugin_data=self.safe(plugin_data),
                             source_chat_title=source_chat_title,
                             source_chat_id=message_source.get('chat_id'),
                             source_message_id=message_source.get('message_id'),
                             source_message_url=_source_message_link(message_source),
                             reaction_counts=message_source.get('reaction_counts'),
                             reaction_counts_checked_at=message_source.get('reaction_counts_checked_at'))
                entry.update(deletion)
                entries.append(entry)
        return {'archives': entries[offset:offset + limit] if limit is not None else entries[offset:], 'total': len(entries)}

    def refresh_archive_reactions(self, job_id, index):
        if type(index) is not int or index < 0:
            raise ValidationError('归档序号必须是非负整数')
        job = self.jobs.get(job_id)
        result = job.get('result') or {}
        items = result.get('items') if isinstance(result, dict) else None
        if (job.get('status') != 'completed' or not isinstance(items, list)
                or index >= len(items) or not isinstance(items[index], dict)
                or items[index].get('archive_deleted')):
            raise NotFoundError('归档作品不存在或已删除')
        manifest_item(job, index, self.config.read())
        result_source = result.get('source') if isinstance(result.get('source'), dict) else {}
        job_source = job.get('source') if isinstance(job.get('source'), dict) else {}
        source = {**job_source, **result_source}
        raw_chat_id, raw_message_id = source.get('chat_id'), source.get('message_id')
        if (type(raw_chat_id) not in (int, str) or not re.fullmatch(r'-?[0-9]+', str(raw_chat_id))
                or type(raw_message_id) not in (int, str) or not re.fullmatch(r'[0-9]+', str(raw_message_id))):
            raise UnavailableError('归档缺少可验证的 Telegram 来源消息身份')
        chat_id, message_id = int(str(raw_chat_id)), int(str(raw_message_id))
        if chat_id == 0 or message_id <= 0:
            raise UnavailableError('归档缺少可验证的 Telegram 来源消息身份')
        callback = getattr(self.runtime, 'refresh_archive_reactions', None) if self.runtime else None
        if not callable(callback):
            raise UnavailableError('Telegram 运行时未连接，暂时无法刷新反应数量')
        value = _sync(callback(job_id, index))
        if not isinstance(value, dict):
            raise UnavailableError('Telegram 运行时返回了无效的反应数据')
        if value.get('chat_id') != chat_id or value.get('message_id') != message_id:
            raise UnavailableError('Telegram 返回的来源消息与归档记录不一致')
        counts = value.get('reaction_counts')
        if not isinstance(counts, list) or len(counts) > 100:
            raise UnavailableError('Telegram 返回的反应数量格式无效')
        for entry in counts:
            if (not isinstance(entry, dict) or type(entry.get('count')) is not int
                    or entry['count'] <= 0
                    or not ((isinstance(entry.get('emoji'), str) and entry['emoji'])
                            or (isinstance(entry.get('label'), str) and entry['label']))):
                raise UnavailableError('Telegram 返回了无效的反应计数')
        checked_at = value.get('reaction_counts_checked_at')
        if not isinstance(checked_at, str) or not checked_at or len(checked_at) > 64:
            raise UnavailableError('Telegram 返回了无效的反应读取时间')
        chat_title = value.get('chat_title')
        if not isinstance(chat_title, str) or not chat_title.strip() or len(chat_title.encode('utf-8')) > 512:
            chat_title = source.get('chat_title')
            if not isinstance(chat_title, str) or not chat_title.strip() or len(chat_title.encode('utf-8')) > 512:
                chat_title = str(chat_id)
        updates = {'reaction_counts': counts, 'reaction_counts_checked_at': checked_at,
                   'chat_title': chat_title}
        source_url = _source_message_link(value)
        if source_url:
            updates['source_url'] = source_url
        saved = self.jobs.update_archive_reactions(
            job_id, index, expected_chat_id=chat_id, expected_message_id=message_id,
            source_updates=updates)
        stored_source = saved.get('result', {}).get('source') or {}
        if (stored_source.get('reaction_counts') != counts
                or stored_source.get('reaction_counts_checked_at') != checked_at):
            raise UnavailableError('反应数量已读取，但持久化读回不一致')
        return {'job_id': job_id, 'index': index,
                'source_chat_title': stored_source.get('chat_title') or str(chat_id),
                'source_chat_id': chat_id, 'source_message_id': message_id,
                'source_message_url': _source_message_link(stored_source),
                'reaction_counts': stored_source.get('reaction_counts'),
                'reaction_counts_checked_at': stored_source.get('reaction_counts_checked_at')}

    def delete_archive(self, job_id, index, spec):
        _object(spec)
        if set(spec) != {'delete_files', 'expected_revision'} or spec.get('delete_files') is not True:
            raise ValidationError('删除必须显式提交 delete_files:true 和 expected_revision；不接受本地路径')
        revision = spec['expected_revision']
        if not isinstance(revision, str) or not re.fullmatch(r'[0-9a-f]{64}', revision):
            raise ValidationError('expected_revision 必须是归档列表给出的有效 token')
        job = self.jobs.get(job_id)
        try:
            reference, root = deletion_target(job, index, self.config.read())
        except ValueError as exc:
            raise ConflictError(str(exc)) from exc
        callback = getattr(self.engine, 'delete_archive_item', None)
        if not callable(callback):
            raise UnavailableError('当前引擎未提供可恢复作品删除能力')
        try:
            result = callback(root, reference, index, revision)
        except ValueError as exc:
            raise ConflictError(str(exc)) from exc
        # Files/index are committed first; failure here is safely retryable with
        # the same revision. Historical job offsets and sibling URLs stay stable.
        self.jobs.mark_archive_deleted(reference, index, revision)
        return dict(result, job_id=job_id, index=index)

    def poster(self, job_id, index):
        return poster_bytes(self.jobs.get(job_id), index, self.config.read())
