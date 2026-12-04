"""Management orchestration independent from Flask and Telegram client imports."""
import hashlib
import inspect
import json
import re
import threading
import uuid
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from organizer.packages import PackageCatalog

from .archives import archive_item, deletion_status, deletion_target, manifest_item, poster_bytes, under, _root as archive_root
from .auth import AuthStore
from .config import ConfigStore
from .errors import ConflictError, NotFoundError, UnavailableError, ValidationError
from .jobs import JobStore, pagination
from .persistence import redact, sanitize, locked
from .runtime import _with_binding


def _object(value, name='请求'):
    if not isinstance(value, Mapping):
        raise ValidationError(name + ' 必须是 JSON 对象')


def _text(value, name, maximum=65536, empty=False):
    if not isinstance(value, str) or len(value.encode('utf-8')) > maximum or '\x00' in value or (not empty and not value.strip()):
        raise ValidationError(name + ' 必须是有效字符串')
    return value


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
        engine_packages = getattr(engine, 'packages', None) if engine is not None else None
        configured_packages = getattr(self.config, 'packages', None)
        # Do not treat MagicMock attributes from isolated fake engines as a
        # package catalog; the catalog must be a real validated instance.
        self.packages = (engine_packages if isinstance(engine_packages, PackageCatalog)
                         else configured_packages if isinstance(configured_packages, PackageCatalog)
                         else PackageCatalog())
        if self.packages.rule_state_dir is None:
            self.packages = self.packages.for_state(self.state_dir)
        self.config.packages = self.packages
        self.config.plugin_state_dir = self.state_dir
        self.jobs = jobs or JobStore(self.state_dir / 'jobs.sqlite3')
        self.jobs.secrets_provider = self.config.secret_values
        self.runtime = runtime
        self.auth = AuthStore(self.state_dir, self.config)
        self._archive_actions_manager = None
        self._archive_actions_lock = threading.Lock()

    @property
    def archive_actions(self):
        with self._archive_actions_lock:
            if self._archive_actions_manager is None:
                from .archive_actions import ArchiveActions
                self._archive_actions_manager = ArchiveActions(self)
        return self._archive_actions_manager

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

    def plugin_packages(self):
        """Return only package metadata explicitly exposed by the catalog."""
        return self.packages.list()

    def plugin_package(self, identifier):
        identifier = plugin_id(identifier)
        package = self.packages.get(identifier)
        if package is None:
            raise NotFoundError('插件包不存在')
        return package

    @staticmethod
    def _settings_revision(options):
        encoded = json.dumps(options, ensure_ascii=False, sort_keys=True,
                             separators=(',', ':'), allow_nan=False).encode('utf-8')
        return hashlib.sha256(encoded).hexdigest()

    def _package_settings_lock(self, package):
        data = package.data(self.state_dir)
        data.ensure()
        return data.root / 'settings-options.lock'

    def _package_settings_unlocked(self, identifier):
        package = self.plugin_package(identifier)
        data = package.data(self.state_dir)
        data.ensure()
        stored = data.read_json('settings', 'options.json', None)
        if stored is None:
            defaults = getattr(package.hooks, 'default_options', None)
            initial = defaults() if callable(defaults) else {}
            from .plugin_options import validate_options
            options = validate_options(identifier, initial, self.packages)
            stored = data.write_json('settings', 'options.json', options)
        if not isinstance(stored, dict):
            raise ValidationError('插件设置文件格式无效')
        from .plugin_options import validate_options
        options = validate_options(identifier, stored, self.packages)
        return package, data, options

    def _package_settings(self, identifier):
        package = self.plugin_package(identifier)
        with locked(self._package_settings_lock(package)):
            return self._package_settings_unlocked(identifier)

    def plugin_settings(self, identifier):
        package = self.plugin_package(identifier)
        with locked(self._package_settings_lock(package)):
            package, _data, options = self._package_settings_unlocked(identifier)
            return {'plugin_id': package.manifest['id'], 'options': options,
                    'revision': self._settings_revision(options)}

    def save_plugin_settings(self, identifier, spec):
        _object(spec)
        if set(spec) != {'options', 'expected_revision'}:
            raise ValidationError('插件设置必须提交 options 和 expected_revision')
        expected = spec['expected_revision']
        if not isinstance(expected, str) or not re.fullmatch(r'[0-9a-f]{64}', expected):
            raise ValidationError('expected_revision 必须是当前插件设置 revision')
        package = self.plugin_package(identifier)
        with locked(self._package_settings_lock(package)):
            package, data, current = self._package_settings_unlocked(identifier)
            revision = self._settings_revision(current)
            if expected != revision:
                raise ConflictError('插件设置已更新，请重新读取后再保存')
            from .plugin_options import validate_options
            options = validate_options(identifier, spec['options'], self.packages)
            if options != current:
                data.write_json('settings', 'options.json', options)
            package, _data, saved = self._package_settings_unlocked(identifier)
            return {'plugin_id': package.manifest['id'], 'options': saved,
                    'revision': self._settings_revision(saved)}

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
        assignment = {'package_id': spec['package_id']} if 'package_id' in spec else {}
        self._plugins().create(identifier, name, file_name, code, **assignment)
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
        assignment = {'package_id': spec['package_id']} if 'package_id' in spec else {}
        self._plugins().update(identifier, code, name=name, filename=file_name, expected_version=expected, **assignment)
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

    def _sync_archive_job(self, job):
        """Recover a committed archive before strict version-bound readers."""
        result = job.get('result')
        reader = getattr(self.engine, 'read_archive', None)
        if (job.get('status') != 'completed' or not callable(reader) or
                not isinstance(result, dict) or not isinstance(result.get('source'), dict) or
                not result.get('plugin_id') or not isinstance(result.get('items'), list) or
                any(not isinstance(item, dict) or 'relative_directory' not in item for item in result['items'])):
            return job
        root = archive_root(job, self.config.read())
        committed = reader(root, result)
        if isinstance(committed, dict):
            if committed.get('plugin_version') != result.get('plugin_version'):
                committed = dict(committed, archive_identity_owner=result.get('archive_identity_owner',
                    self._manifest_owner(result, job, self.packages, resolve_rules=False)))
            from .jobs import stable_archive_result
            if stable_archive_result(result, committed) != result:
                return self.jobs.sync_archive_result(job['id'], committed)
        return job

    def latest_archive_rule(self, job_id):
        job = self._sync_archive_job(self.jobs.get(job_id))
        result = job.get('result') or {}
        identifier = result.get('plugin_id', job.get('plugin_id'))
        version = self._plugin(identifier).get('version')
        if type(version) is not int or version < 1:
            raise UnavailableError('无法确认最新保存规则版本，未执行旧版本')
        return version

    def ensure_archive_rule(self, job_id, index, version):
        """Lazily replan this source with cached media and frozen job options."""
        from .runtime import TelegramRuntime, _job_options, _preview_options, _PolicySkip
        job = self._sync_archive_job(self.jobs.get(job_id))
        _item, root, _record = archive_item(job, index, self.config.read())
        result = job['result']
        if type(version) is not int or version < result['plugin_version']:
            raise ConflictError('归档已由更新规则提交，请重新刷新')
        if result['plugin_version'] == version:
            return job
        identifier, message = result['plugin_id'], result['source']
        options = _job_options(dict(job, plugin_id=identifier), self.packages)
        snapshot = job.get('snapshot') or {}
        controls = _preview_options(message, version, options, snapshot.get('authors', []))
        try:
            guard = TelegramRuntime(self, None, legacy_app=getattr(self.runtime, 'legacy_app', None))
            policies = [snapshot]
            channel = guard._find_channel(job['channel_id']) if job.get('channel_id') else None
            if channel is not None:
                guard._assert_current_channel(channel, job)
                policies.append(guard._selected_policy(channel, job))
            preview = self.engine.preview(identifier, message, controls)
            for policy in policies:
                # Options remain frozen; current authors/media/filter are safety
                # restrictions, not a source of new artifact parameters.
                policy_preview = preview
                if policy.get('authors', []) != snapshot.get('authors', []):
                    policy_preview = self.engine.preview(identifier, message,
                        _preview_options(message, version, options, policy.get('authors', [])))
                guard._assert_preview_allowed(policy, message, policy_preview)
                if not guard._download_filter_accepts(policy, message):
                    raise _PolicySkip('下载过滤器拒绝（固定或当前策略）')
            if channel is not None:
                guard._assert_current_channel(guard._find_channel(job['channel_id']), job)
            payload = job.get('payload') or {}
            media_paths = {**(payload.get('downloaded_media_paths') or {}), **(payload.get('media_paths') or {})}
            self.engine.organize(identifier, message, media_paths, root, controls)
            return self._sync_archive_job(job)
        except (ConflictError, NotFoundError):
            raise
        except Exception as exc:
            raise UnavailableError('最新规则重新规划或归档同步未完成；未回退旧规则，可安全重试') from exc

    def delete_plugin(self, identifier):
        self._plugin(identifier)
        if any(c.get('organizer') == identifier or any(rule.get('plugin_id') == identifier
               for rule in c.get('organizer_rules', [])) for c in self.config.channels()):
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
        # Preserve only explicit host-reserved preview controls; plugin-specific
        # keys are normalized by the installed package's real validator.
        controls = {}
        if 'plugin_version' in options:
            version = options['plugin_version']
            if type(version) is not int or version < 1:
                raise ValidationError('plugin_version 必须是正整数')
            controls['plugin_version'] = version
        if 'authors' in options:
            authors = options['authors']
            if not isinstance(authors, list) or len(authors) > 1000 or any(not isinstance(v, str) for v in authors):
                raise ValidationError('authors 必须是字符串数组')
            controls['authors'] = authors
        from .plugin_options import validate_options
        plugin_options = {key: value for key, value in options.items()
                          if key not in ('plugin_version', 'authors')}
        safe_options = validate_options(identifier, plugin_options, self.packages)
        safe_options.update(controls)
        from organizer.errors import RuleMatchSkip
        try:
            return self.engine.preview(identifier, payload, options=safe_options)
        except RuleMatchSkip as exc:
            return dict(exc.decision, metadata=exc.metadata, items=[])

    def routing_preview(self, body):
        from . import routing
        from .config import validate_filter
        from organizer.engine import _message
        _object(body)
        if set(body) - {'channel', 'message'}:
            raise ValidationError('路由预览只接受 channel 和 message；脚本须先保存')
        channel = body.get('channel')
        _object(channel, 'channel')
        if 'code' in channel:
            raise ValidationError('预览不接受未保存脚本')
        validate_filter(channel.get('download_filter', ''))
        self.config._media_types(channel.get('media_types', []))
        message = _message(body.get('message'))
        _text(message.get('caption', ''), 'caption', 65536, empty=True)
        if len(message.get('media', [])) > 100:
            raise ValidationError('预览媒体最多 100 项')
        normalized = routing.configuration(channel, self.packages, self.state_dir)
        candidate = dict(channel, **normalized)
        for rule in normalized['organizer_rules']:
            self._plugin(rule['plugin_id'])
        application = getattr(self.runtime, 'legacy_app', None) if self.runtime else None
        if not routing.filter_accepts(candidate, message, application):
            return dict(status='filtered', reason='任务下载过滤器拒绝', trace=[])
        return routing.select(self.engine, candidate, message)

    def save_channel(self, patch, identifier=None, revision=None):
        _object(patch)
        from . import routing
        existing = next((c for c in self.config.channels() if c['id'] == identifier), {}) if identifier else {}
        draft = routing.channel_patch(existing, patch, self.packages, self.state_dir)
        candidate = dict(existing, **draft)
        for rule in routing.configuration(candidate, self.packages, self.state_dir)['organizer_rules']:
            try:
                saved = self._plugin(rule['plugin_id'])
            except NotFoundError as exc:
                raise ValidationError('指定的整理规则不存在') from exc
            if draft['routing_mode'] == 'first_match' and rule['enabled'] and not saved.get('supports_match'):
                raise ValidationError('多规则分流要求 match 入口：' + rule['plugin_id'])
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
        from . import routing
        if channel.get('routing_mode') == 'first_match':
            channel = routing.freeze(channel, self.engine, self.packages)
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

    @staticmethod
    def _archive_source(job, result):
        job_source = job.get('source') if isinstance(job.get('source'), dict) else {}
        result_source = result.get('source') if isinstance(result.get('source'), dict) else {}
        return {**job_source, **result_source}

    @staticmethod
    def _safe_archive_value(value, depth=0):
        """Bound generated card data and remove credentials/local file metadata."""
        if depth > 12:
            raise ValidationError('归档卡片数据嵌套过深')
        blocked = ('password', 'secret', 'token', 'credential', 'session', 'authorization',
                   'api_hash', 'path', 'directory', 'filename', 'manifest', 'files')
        if isinstance(value, Mapping):
            cleaned = {}
            for key, item in value.items():
                if not isinstance(key, str) or any(part in key.lower() for part in blocked):
                    continue
                cleaned[key] = ManagementService._safe_archive_value(item, depth + 1)
            return cleaned
        if isinstance(value, list):
            return [ManagementService._safe_archive_value(item, depth + 1) for item in value[:512]]
        if value is None or type(value) in (str, int, bool):
            return value[:65536] if isinstance(value, str) else value
        if type(value) is float:
            import math
            if math.isfinite(value):
                return value
        raise ValidationError('归档卡片必须是有限 JSON 数据')

    def _archive_identity(self, job, result, item, index, owner, root):
        # Display ownership may be attached later. Reproduce the original
        # direct-ID hash so old unknown-rule archives retain their stable IDs.
        owner = self._manifest_owner(result, job, self.packages, resolve_rules=False)
        if 'archive_identity_owner' in result:
            owner = result['archive_identity_owner']
        source = self._archive_source(job, result)
        chat_id = source.get('chat_id')
        media_group_id, message_id = source.get('media_group_id'), source.get('message_id')
        stable_source = None
        if type(chat_id) in (str, int) and str(chat_id):
            if media_group_id not in (None, '') and type(media_group_id) in (str, int):
                stable_source = ['chat', str(chat_id), 'group', str(media_group_id)]
            elif type(message_id) in (str, int) and str(message_id):
                stable_source = ['chat', str(chat_id), 'message', str(message_id)]
        key = item.get('key')
        stable_key = str(key) if type(key) in (str, int) and not isinstance(key, bool) and str(key) else None
        if stable_source is not None and stable_key is not None:
            identity = {'plugin_id': owner or None, 'source': stable_source, 'item_key': stable_key}
            if owner is None:
                reported = result.get('plugin_id', job.get('plugin_id'))
                identity['unregistered_package'] = reported if isinstance(reported, str) and len(reported) <= 64 else ''
            source_identity = {'kind': 'telegram', 'value': stable_source}
        else:
            # Old rows without durable source/item identity remain addressable
            # by their managed folder, never by title or reaction/card data.
            directory = item.get('directory')
            try:
                relative = str(under(root, directory).relative_to(root)) if isinstance(directory, str) else ''
            except (ValueError, TypeError):
                relative = ''
            if not relative:
                relative = 'legacy-job:{}:index:{}'.format(job.get('id', ''), index)
            identity = {'plugin_id': owner, 'legacy_directory': relative}
            source_identity = {'kind': 'legacy-directory', 'value': relative}
            stable_key = None
        digest = hashlib.sha256(json.dumps(identity, ensure_ascii=False, sort_keys=True,
                                           separators=(',', ':')).encode('utf-8')).hexdigest()
        return 'arc_' + digest, source, source_identity, stable_key

    @staticmethod
    def _manifest_owner(result, job, catalog, *, resolve_rules=True):
        try:
            row = dict(job) if isinstance(job, dict) else {}
            # SQLite rows expose plugin_id=None even for pre-package jobs. Treat
            # that as absent metadata, but an explicit unknown string remains a
            # hard ownership failure in PackageCatalog.owner.
            if 'plugin_id' not in result and row.get('plugin_id') is None:
                row.pop('plugin_id', None)
            owner = catalog.owner(result, row, resolve_rules=resolve_rules)
        except (AttributeError, TypeError, ValueError):
            return None
        return owner if isinstance(owner, str) else None

    def _project_archive(self, package, item, source, context, archive_id):
        hooks = getattr(package, 'hooks', None)
        projector = getattr(hooks, 'project_archive', None)
        if not callable(projector):
            raise ValidationError('插件未声明归档展示投影')
        projection = projector(item, source, context)
        if not isinstance(projection, dict):
            raise ValidationError('插件归档投影必须是对象')
        expected = package.manifest.get('schema_version')
        if type(expected) is not int or type(projection.get('schema_version')) is not int or projection['schema_version'] != expected:
            raise ValidationError('插件归档 schema 不受支持')
        cleaned = self._safe_archive_value(projection)
        encoded = json.dumps(cleaned, ensure_ascii=False, sort_keys=True, allow_nan=False)
        if len(encoded.encode('utf-8')) > 65536:
            raise ValidationError('插件归档投影超过 64 KiB')
        data = package.data(self.state_dir)
        data.ensure()
        identity = {'archive_id': archive_id, 'plugin_id': package.manifest['id'],
                    'source_identity': context['source_identity'], 'item_key': context.get('item_key')}
        old_identity = data.read_json('state', 'archive-identities/{}.json'.format(archive_id), None)
        if old_identity is not None and old_identity != identity:
            raise ValidationError('稳定归档身份已由其他来源占用')
        if old_identity != identity:
            data.write_json('state', 'archive-identities/{}.json'.format(archive_id), identity)
        relative = 'archive-cards/{}.json'.format(archive_id)
        if data.read_json('generated', relative, None) != cleaned:
            data.write_json('generated', relative, cleaned)
        return cleaned

    def _archive_entries(self, *, project=True, jobs=None):
        from .archive_query import archive_metadata, timestamp
        config, entries, seen = self.config.read(), [], {}
        completed_times = self.jobs.archive_completed_times()
        for job in (self._all_jobs('completed') if jobs is None else jobs):
            if job.get('status') != 'completed':
                continue
            try:
                job = self._sync_archive_job(job)
            except (ValueError, OSError, KeyError, TypeError, AttributeError, ConflictError, NotFoundError):
                # Existing strict readers still decide whether the old row is
                # visible. A corrupt/missing root must not authorize a fallback.
                pass
            result = job.get('result') or {}
            if not isinstance(result, dict) or not isinstance(result.get('items', []), list):
                continue
            for index, item in enumerate(result.get('items') or []):
                if not isinstance(item, dict) or item.get('archive_deleted'):
                    continue
                deletion = deletion_status(self.engine, job, index, config)
                if not deletion.pop('present', True):
                    revision = deletion.get('deletion_revision')
                    if revision:
                        self.jobs.mark_archive_deleted(result, index, revision)
                    continue
                try:
                    _verified_item, root, record = archive_item(job, index, config)
                except NotFoundError:
                    continue
                owner = self._manifest_owner(result, job, self.packages)
                archive_id, source, source_identity, stable_key = self._archive_identity(
                    job, result, item, index, owner, root)
                metadata = archive_metadata(job, item, record, source)
                metadata['archived_at'] = completed_times.get(job['id']) or metadata['archived_at']
                if archive_id in seen:
                    old = seen[archive_id]
                    stamp = timestamp(metadata['archived_at'])
                    prior = timestamp(old.get('archived_at'))
                    if stamp is not None and (prior is None or stamp < prior):
                        old['archived_at'] = metadata['archived_at']
                    continue
                version = result.get('plugin_version', job.get('plugin_version'))
                poster_url = None
                if isinstance(item.get('poster'), str) and record.get('poster'):
                    poster_url = '/api/organizer/archives/{}/{}/poster'.format(job['id'], index)
                supported, plugin_data, compatibility = False, {}, {}
                package = self.packages.get(owner) if owner else None
                if package is not None and project:
                    context = {'archive_id': archive_id, 'job_id': job['id'], 'index': index,
                               'plugin_id': owner, 'plugin_version': version,
                               'poster_url': poster_url, 'source_identity': source_identity,
                               'item_key': stable_key}
                    try:
                        plugin_data = self._project_archive(package, item, source, context, archive_id)
                        compatibility = plugin_data.get('compatibility', {})
                        supported = True
                    except (ValidationError, ValueError, TypeError, KeyError, AttributeError, ImportError):
                        # Preserve a generic row for future/unknown card data.
                        # Display/action support is not filesystem authority.
                        try:
                            raw_data = item.get('metadata', {})
                            plugin_data = self._safe_archive_value(raw_data)
                        except ValidationError:
                            plugin_data = {}
                elif project:
                    raw = item.get('metadata', {})
                    try:
                        plugin_data = self._safe_archive_value(raw)
                    except ValidationError:
                        plugin_data = {}
                rule_id = result.get('plugin_id', job.get('plugin_id'))
                rule_info = self.packages.rule_info(rule_id, version)
                entry = {'archive_id': archive_id, 'plugin_id': owner, 'rule_id': rule_id,
                         'rule_name': rule_info.get('name', rule_id),
                         'plugin_version': version, 'plugin_data': self.safe(plugin_data),
                         'plugin_actions_supported': supported,
                         'title': item.get('title', ''), 'author': item.get('author', ''),
                         'plot': item.get('plot', ''), 'directory': item.get('directory', ''),
                         'poster_url': poster_url, 'job_id': job['id'], 'index': index}
                if supported and isinstance(compatibility, Mapping):
                    # Packages may add their own public display fields, but
                    # cannot replace host-selected identity or file authority.
                    reserved = {'archive_id', 'plugin_id', 'rule_id', 'rule_name', 'plugin_version', 'plugin_data',
                                'plugin_actions_supported', 'directory', 'job_id', 'index',
                                'deletable', 'deletion_revision', 'deletion_reason'}
                    for key, value in compatibility.items():
                        if key not in reserved:
                            entry[key] = value
                entry.update(deletion)
                # Query identity and byte evidence are host-owned, not renderer overrides.
                entry.update(metadata)
                entry['plugin_name'] = package.manifest.get('name', owner) if package is not None else ''
                entry['source_message_id'] = source.get('message_id')
                if owner is None:
                    entry.update(deletable=False, deletion_revision=None,
                                 deletion_reason='归档所有者不可用；已保留原记录')
                entries.append(entry)
                seen[archive_id] = entry
        return entries

    def archives(self, limit=None, offset=0, *, query=None):
        from . import archive_query
        pagination(limit if limit is not None else 1000, offset)
        entries = self._archive_entries()
        selected, normalized = archive_query.apply(self, entries, query, archive_query.capabilities(self))
        return {'archives': selected[offset:offset + limit] if limit is not None else selected[offset:],
                'total': len(selected), 'unfiltered_total': len(entries), 'offset': offset,
                'query': normalized}

    def archive_options(self):
        from . import archive_query
        return archive_query.options(self, self._archive_entries(), archive_query.capabilities(self))

    def archive_action_preview(self, identifier, action):
        return self.archive_actions.preview(identifier, action)

    def start_archive_action(self, identifier, action, body):
        return self.archive_actions.start(identifier, action, body)

    def _all_archive_entries(self, *, project=True):
        # One complete local snapshot, without query-extension side effects.
        return self._archive_entries(project=project)

    def _archive_by_id(self, archive_id, *, project=True):
        if not isinstance(archive_id, str) or not re.fullmatch(r'arc_[0-9a-f]{64}', archive_id):
            raise NotFoundError('归档作品不存在')
        for entry in self._all_archive_entries(project=project):
            if entry['archive_id'] == archive_id:
                return entry
        raise NotFoundError('归档作品不存在或已删除')

    def _archive_record_by_id(self, archive_id):
        """Find the stable job/index after a committed deletion for safe retry."""
        config = self.config.read()
        for job in self._all_jobs('completed'):
            result = job.get('result') or {}
            items = result.get('items') if isinstance(result, dict) else None
            if not isinstance(items, list):
                continue
            owner = self._manifest_owner(result, job, self.packages)
            for index, item in enumerate(items):
                if not isinstance(item, dict):
                    continue
                try:
                    root = archive_root(job, config)
                    candidate, source, source_identity, stable_key = self._archive_identity(
                        job, result, item, index, owner, root)
                except (ValueError, TypeError, KeyError, OSError):
                    continue
                if candidate != archive_id:
                    continue
                if not owner or self.packages.get(owner) is None:
                    raise ConflictError('归档所有者未安装，不能执行删除')
                return {'archive_id': archive_id, 'plugin_id': owner,
                        'job_id': job['id'], 'index': index, 'plugin_actions_supported': False,
                        'deletable': True, 'deletion_revision': None}
        raise NotFoundError('归档作品不存在或已删除')

    def archive_action(self, archive_id, action, body=None):
        if not isinstance(action, str) or not re.fullmatch(r'[a-z][a-z0-9_]{0,63}', action):
            raise ValidationError('无效归档动作')
        if body is not None:
            _object(body, 'action body')
        entry = self._archive_by_id(archive_id)
        owner = entry.get('plugin_id')
        package = self.plugin_package(owner) if isinstance(owner, str) else None
        if package is None or not entry.get('plugin_actions_supported'):
            raise ConflictError('插件归档 schema 不支持该动作')
        hooks = getattr(package, 'hooks', None)
        callback = getattr(hooks, 'archive_action', None)
        if not callable(callback):
            raise ValidationError('插件未声明归档动作')
        result = callback(self, entry['job_id'], entry['index'], action, body)
        if not isinstance(result, Mapping):
            raise UnavailableError('插件归档动作返回格式无效')
        updated = self._archive_by_id(archive_id)
        public = dict(result)
        public['archive'] = updated
        public['archive_entry'] = updated
        return self.safe(public)

    def refresh_archive_reactions(self, job_id, index):
        """Compatibility dispatcher for the former job/index endpoint."""
        if type(index) is not int or index < 0:
            raise ValidationError('归档序号必须是非负整数')
        entry = next((value for value in self._all_archive_entries()
                      if value['job_id'] == job_id and value['index'] == index), None)
        if entry is None:
            raise NotFoundError('归档作品不存在或已删除')
        result = self.archive_action(entry['archive_id'], 'refresh_reactions', {})
        legacy = {key: result[key] for key in (
            'job_id', 'index', 'source_chat_title', 'source_chat_id', 'source_message_id',
            'source_message_url', 'reaction_counts', 'reaction_counts_checked_at') if key in result}
        legacy['archive'] = result['archive']
        return legacy

    def _delete_archive_record(self, job_id, index, spec):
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

    def delete_archive_item(self, archive_id, spec):
        try:
            entry = self._archive_by_id(archive_id, project=False)
            if not entry.get('deletable') or entry.get('deletion_revision') is None:
                raise ConflictError(entry.get('deletion_reason') or '归档当前不可删除')
            if not entry.get('plugin_id'):
                raise ConflictError('归档所有者未安装，不能执行删除')
        except NotFoundError:
            # An ID remains retryable after a crash committed the engine
            # tombstone but before the job audit row was updated. The job is
            # only a lookup key; the engine revalidates ownership and revision.
            entry = self._archive_record_by_id(archive_id)
        return self._delete_archive_record(entry['job_id'], entry['index'], spec)

    def delete_archive(self, job_id, index, spec):
        """Compatibility job/index wrapper; all authorization remains server-side."""
        entry = next((value for value in self._all_archive_entries(project=False)
                      if value['job_id'] == job_id and value['index'] == index), None)
        if entry is None:
            if type(index) is not int or index < 0:
                raise NotFoundError('归档作品不存在或已删除')
            job = self.jobs.get(job_id)
            result = job.get('result') or {}
            items = result.get('items') if isinstance(result, dict) else None
            if (job.get('status') != 'completed' or not isinstance(items, list)
                    or index >= len(items) or not isinstance(items[index], dict)):
                raise NotFoundError('归档作品不存在或已删除')
            owner = self._manifest_owner(result, job, self.packages)
            if not owner or self.packages.get(owner) is None:
                raise ConflictError('归档所有者未安装，不能执行删除')
            return self._delete_archive_record(job_id, index, spec)
        if not entry.get('deletable') or entry.get('deletion_revision') is None:
            raise ConflictError(entry.get('deletion_reason') or '归档当前不可删除')
        return self._delete_archive_record(job_id, index, spec)

    def poster(self, job_id, index):
        return poster_bytes(self.jobs.get(job_id), index, self.config.read())
