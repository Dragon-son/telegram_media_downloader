"""Validated, locked read/modify/write of the existing downloader YAML."""
import copy
import hashlib
import io
import json
import re
import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Tuple
from urllib.parse import parse_qs, urlparse

from .errors import ConflictError, NotFoundError, ValidationError
from .persistence import atomic_write, blank_secret, is_secret, locked, plain, redact, secret_values
from organizer.packages import PackageCatalog
from .plugin_options import channel_options, channel_patch, aliases, legacy_fields
from . import routing

MEDIA_TYPES = ('audio', 'photo', 'video', 'document', 'voice', 'video_note', 'animation', 'sticker')

RESTART_FIELDS = ('api_id', 'api_hash', 'bot_token', 'proxy', 'web_host', 'web_port', 'web_login_secret',
                  'session_file_path', 'max_download_task', 'max_concurrent_transmissions', 'debug_web')
CHANNEL_SETTINGS = {'chat', 'chat_id', 'last_read_message_id', 'ids_to_retry'}
RUNTIME_FIELDS = {'last_read_message_id', 'ids_to_retry'}
SCHEMA = {
    'api_id': {'type': 'integer', 'minimum': 1, 'label': 'Telegram API ID', 'restart_required': True},
    'api_hash': {'type': 'string', 'label': 'Telegram API Hash', 'secret': True, 'restart_required': True},
    'bot_token': {'type': 'string', 'label': 'Bot Token', 'secret': True, 'restart_required': True},
    'save_path': {'type': 'string', 'label': '下载目录'},
    'max_download_task': {'type': 'integer', 'minimum': 1, 'maximum': 128, 'label': '并发下载任务', 'restart_required': True},
    'max_concurrent_transmissions': {'type': 'integer', 'minimum': 1, 'maximum': 1000, 'label': '并发传输', 'restart_required': True},
    'web_host': {'type': 'string', 'label': 'Web 监听地址', 'restart_required': True},
    'web_port': {'type': 'integer', 'minimum': 1, 'maximum': 65535, 'label': 'Web 端口', 'restart_required': True},
    'web_login_secret': {'type': 'string', 'secret': True, 'label': '原版 Web 登录密码', 'restart_required': True},
    'language': {'type': 'string', 'label': '语言'},
    'log_level': {'type': 'string', 'enum': ['TRACE', 'DEBUG', 'INFO', 'WARNING', 'ERROR', 'CRITICAL'], 'label': '日志等级'},
    'media_types': {'type': 'array', 'items': list(MEDIA_TYPES), 'label': '下载媒体类型'},
    'hide_file_name': {'type': 'boolean', 'label': '隐藏文件名'},
    'enable_download_txt': {'type': 'boolean', 'label': '保存消息文字'},
    'drop_no_audio_video': {'type': 'boolean', 'label': '跳过无音轨视频'},
    'after_upload_telegram_delete': {'type': 'boolean', 'label': '上传后删除本地文件'},
    'date_format': {'type': 'string', 'label': '日期格式'},
    'proxy': {'type': 'object', 'label': 'Telegram 代理', 'restart_required': True},
    'temp_save_path': {'type': 'string', 'label': '临时下载目录'},
    'session_file_path': {'type': 'string', 'label': 'Telegram 会话目录'},
    'log_file_path': {'type': 'string', 'label': '日志目录'},
    'file_formats': {'type': 'object', 'label': '文件扩展名规则'},
    'file_path_prefix': {'type': 'array', 'label': '目录层级规则'},
    'file_name_prefix': {'type': 'array', 'label': '文件命名规则'},
    'file_name_prefix_split': {'type': 'string', 'label': '文件名分隔符'},
    'start_timeout': {'type': 'integer', 'minimum': 1, 'maximum': 86400, 'label': '启动超时'},
    'allowed_user_ids': {'type': 'array', 'label': 'Bot 允许用户 ID'},
    'debug_web': {'type': 'boolean', 'label': 'Web 调试模式'},
    'restart_program': {'type': 'boolean', 'label': '允许程序重启'},
    'upload_drive': {'type': 'object', 'label': '云盘上传配置'},
}
# No global Application setting is hot-applied by this offline control layer.
# Mark known fields and unknown extension changes conservatively rather than claiming live effects.
RESTART_FIELDS = tuple(dict.fromkeys(RESTART_FIELDS + tuple(SCHEMA)))
for _schema in SCHEMA.values():
    _schema['restart_required'] = True


def _mapping(value, name) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise ValidationError(name + ' 必须是对象')
    return value


def _integer(value, name, low=0, high=2**63 - 1):
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise ValidationError('{} 必须是 {}..{} 的整数'.format(name, low, high))


def _string(value, name, maximum=4096, empty=True):
    if not isinstance(value, str) or len(value) > maximum or '\x00' in value or (not empty and not value.strip()):
        raise ValidationError(name + ' 必须是有效字符串')


def _json_value(value, depth=0):
    if depth > 32:
        raise ValidationError('配置嵌套过深')
    if isinstance(value, Mapping):
        for key, item in value.items():
            if not isinstance(key, str) or '\x00' in key:
                raise ValidationError('配置字段名必须是字符串')
            _json_value(item, depth + 1)
    elif isinstance(value, list):
        for item in value:
            _json_value(item, depth + 1)
    elif value is not None and not isinstance(value, (str, bool, int, float)):
        raise ValidationError('配置只接受 JSON 数据')
    elif isinstance(value, float):
        import math
        if not math.isfinite(value):
            raise ValidationError('配置数字必须有限')


def _merge(old, patch):
    """Modify round-trip mappings in place, retaining comments and unknown keys."""
    for key, value in patch.items():
        if is_secret(key) and blank_secret(value):
            continue
        previous = old.get(key)
        if isinstance(value, Mapping):
            if not isinstance(previous, Mapping):
                old[key] = {}
            _merge(old[key], value)
        elif isinstance(value, list):
            items = []
            old_items = previous if isinstance(previous, list) else []
            for index, item in enumerate(value):
                if isinstance(item, Mapping):
                    identity = next((k for k in ('id', 'name') if k in item), None)
                    candidates = [v for v in old_items if isinstance(v, Mapping) and identity and v.get(identity) == item[identity]]
                    base = candidates[0] if candidates else (old_items[index] if not identity and index < len(old_items) and isinstance(old_items[index], Mapping) else {})
                    base = copy.deepcopy(base)
                    _merge(base, item)
                    items.append(base)
                else:
                    items.append(copy.deepcopy(item))
            old[key] = items
        else:
            old[key] = copy.deepcopy(value)
    return old


def normalize_chat_id(value):
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise ValidationError('chat_id 必须是 Telegram ID 或链接')
    text = str(value).strip()
    if re.fullmatch(r'-?\d+', text):
        number = int(text)
        if not number or not -(2**63) < number < 2**63:
            raise ValidationError('无效 Telegram ID')
        return number
    if text.startswith(('t.me/', 'telegram.me/')):
        text = 'https://' + text
    if text.startswith('tg://'):
        parsed = urlparse(text)
        query = parse_qs(parsed.query)
        if parsed.netloc == 'resolve' and 'domain' in query:
            text = '@' + query['domain'][0]
        elif parsed.netloc == 'privatepost' and query.get('channel', [''])[0].isdigit():
            return normalize_chat_id('-100' + query['channel'][0])
        else:
            raise ValidationError('不支持的 Telegram 链接')
    elif '://' in text:
        parsed = urlparse(text)
        if parsed.scheme not in ('https', 'http') or parsed.netloc.lower() not in ('t.me', 'telegram.me', 'www.t.me'):
            raise ValidationError('必须是 Telegram 链接')
        parts = [p for p in parsed.path.split('/') if p]
        if parts and parts[0] == 's':
            parts = parts[1:]
        if len(parts) in (2, 3) and parts[0] == 'c' and parts[1].isdigit() and (len(parts) == 2 or parts[2].isdigit()):
            return normalize_chat_id('-100' + parts[1])
        if len(parts) == 1 and re.fullmatch(r'\+[A-Za-z0-9_-]+', parts[0]):
            return 'https://t.me/' + parts[0]
        if len(parts) == 2 and parts[0] == 'joinchat' and re.fullmatch(r'[A-Za-z0-9_-]+', parts[1]):
            return 'https://t.me/+' + parts[1]
        if not parts or len(parts) > 2 or (len(parts) == 2 and not parts[1].isdigit()):
            raise ValidationError('无效 Telegram 频道链接')
        text = '@' + parts[0]
    if re.fullmatch(r'@?[A-Za-z][A-Za-z0-9_]{2,31}', text):
        return '@' + text.lstrip('@').lower()
    raise ValidationError('无效 Telegram ID/用户名/链接')


_FILTER_TOKEN = re.compile(r"\s*(\d{4}-\d{1,2}-\d{1,2}\s+\d{1,2}:\d{1,2}:\d{1,2}|"
    r"r?'(?:[^'\\]|\\.)*'|\d+(?:TB|GB|MB|KB|B)?|[A-Za-z_][A-Za-z0-9_]*|>=|<=|==|!=|&&|\|\||[=+*/()<>-])")


def validate_filter(expression):
    _string(expression, 'download_filter', 8192)
    if not expression.strip():
        return
    # Parse the upstream filter DSL without evaluating it, importing PLY, or writing parser tables.
    tokens, at = [], 0
    while at < len(expression):
        match = _FILTER_TOKEN.match(expression, at)
        if not match:
            if expression[at:].strip():
                raise ValidationError('download_filter 包含无效符号')
            break
        tokens.append(match.group(1))
        at = match.end()
    position = 0
    operators = {'or': 1, '||': 1, 'and': 2, '&&': 2, '=': 3, '==': 3, '!=': 3,
                 '>': 4, '<': 4, '>=': 4, '<=': 4, '+': 5, '-': 5, '*': 6, '/': 6}

    def parse(minimum=0):
        nonlocal position
        if position >= len(tokens):
            raise ValidationError('download_filter 表达式不完整')
        token = tokens[position]
        position += 1
        if token == '-':
            parse(7)
        elif token == '(':
            parse()
            if position >= len(tokens) or tokens[position] != ')':
                raise ValidationError('download_filter 括号不匹配')
            position += 1
        elif token in operators or token == ')':
            raise ValidationError('download_filter 缺少操作数')
        while position < len(tokens) and operators.get(tokens[position], -1) >= minimum:
            precedence = operators[tokens[position]]
            position += 1
            parse(precedence + 1)
    parse()
    if position != len(tokens):
        raise ValidationError('download_filter 语法无效（不允许函数或属性访问）')


class ConfigStore:
    yaml: Any
    def __init__(self, config_path, state_dir=None, *, packages=None, plugin_state_dir=None):
        self.path = Path(config_path).absolute()
        self.config_path = self.path
        self.state_dir = Path(state_dir).absolute() if state_dir else self.path.parent
        self.packages = packages if packages is not None else PackageCatalog()
        self.plugin_state_dir = Path(plugin_state_dir).absolute() if plugin_state_dir else self.state_dir / 'organizer-state'
        self.packages = self.packages.for_state(self.plugin_state_dir)
        self.lock_path = self.path.with_name(self.path.name + '.organizer.lock')
        try:
            from ruamel.yaml import YAML
            self.yaml = YAML(typ='rt')
            self.yaml.preserve_quotes = True
            self.yaml.allow_duplicate_keys = False
            self._roundtrip = True
        except ImportError:
            import yaml
            self.yaml, self._roundtrip = yaml, False

    def _load(self) -> Tuple[dict, str]:
        if self.path.is_symlink():
            raise ValidationError('配置文件不能是符号链接')
        text = self.path.read_text(encoding='utf-8') if self.path.exists() else ''
        try:
            data = self.yaml.load(text) if self._roundtrip else self.yaml.safe_load(text)
        except Exception as exc:
            raise ValidationError('YAML 配置解析失败，请检查格式') from exc
        data = {} if data is None else data
        _mapping(data, '配置')
        self._secret_cache = secret_values(data)
        return data, hashlib.sha256(text.encode('utf-8')).hexdigest()

    def _write(self, data):
        out = io.StringIO()
        if self._roundtrip:
            self.yaml.dump(data, out)
        else:
            self.yaml.safe_dump(plain(data), out, allow_unicode=True, sort_keys=False)
        atomic_write(self.path, out.getvalue())

    def read(self) -> dict:
        with locked(self.lock_path):
            return plain(self._load()[0])

    def secret_values(self):
        try:
            return secret_values(self.read())
        except (ValidationError, OSError):
            # Error rendering/logging must remain JSON and redacted when an external editor breaks YAML.
            return list(getattr(self, '_secret_cache', []))

    def _settings(self, data, revision):
        configured = []
        settings = {k: v for k, v in data.items() if k not in CHANNEL_SETTINGS}
        return {'settings': redact(settings, configured=configured), 'configured_secrets': configured,
                'revision': revision, 'restart_required_fields': list(RESTART_FIELDS), 'schema': copy.deepcopy(SCHEMA)}

    def read_settings(self) -> dict:
        with locked(self.lock_path):
            data, revision = self._load()
            return self._settings(data, revision)

    def _guard(self, expected, actual):
        if expected is not None and expected != actual:
            raise ConflictError('配置已被其他请求或运行时更新，请刷新后重试')

    def _validate_settings(self, patch: Mapping[str, Any]):
        _mapping(patch, 'settings')
        _json_value(patch)
        if CHANNEL_SETTINGS.intersection(patch):
            raise ValidationError('频道配置必须通过 channels 接口管理')
        patch = dict(patch)
        booleans = ('hide_file_name', 'enable_download_txt', 'drop_no_audio_video', 'after_upload_telegram_delete',
                    'debug_web', 'restart_program')
        for key, value in patch.items():
            if is_secret(key) and blank_secret(value):
                continue
            if key in booleans and not isinstance(value, bool):
                raise ValidationError(key + ' 必须为布尔值')
            if key in SCHEMA and SCHEMA[key]['type'] == 'string':
                _string(value, key)
            if key == 'api_id':
                try:
                    normalized = int(value) if isinstance(value, str) and re.fullmatch(r'[0-9]+', value) else value
                except ValueError as exc:
                    raise ValidationError('api_id 必须是正 64 位整数') from exc
                _integer(normalized, key, 1)
                patch[key] = normalized
            if key == 'web_port':
                _integer(value, key, 1, 65535)
            if key in ('max_download_task', 'max_concurrent_transmissions', 'start_timeout', 'forward_limit'):
                _integer(value, key, 1, {'max_download_task': 128, 'max_concurrent_transmissions': 1000}.get(key, 86400))
            if key in ('save_path', 'temp_save_path', 'session_file_path', 'log_file_path'):
                self._validate_path(value, key, empty=False)
            if key == 'web_host':
                _string(value, key, 255, empty=False)
            if key == 'log_level' and value not in SCHEMA['log_level']['enum']:
                raise ValidationError('无效 log_level')
            if key == 'media_types':
                self._media_types(value)
            if key == 'file_formats':
                value = _mapping(value, key)
                for formats in value.values():
                    if not isinstance(formats, list) or any(not isinstance(f, str) for f in formats):
                        raise ValidationError('file_formats 必须是字符串数组映射')
            if key == 'proxy':
                value = _mapping(value, key)
                if 'port' in value:
                    _integer(value['port'], 'proxy.port', 1, 65535)
                if 'enabled' in value and not isinstance(value['enabled'], bool):
                    raise ValidationError('proxy.enabled 必须为布尔值')
                if 'scheme' in value and value['scheme'] not in ('http', 'socks4', 'socks5'):
                    raise ValidationError('不支持的代理协议')
                for field in ('hostname', 'username', 'password'):
                    if field in value and not (is_secret(field) and blank_secret(value[field])):
                        _string(value[field], 'proxy.' + field)
            if key == 'upload_drive':
                value = _mapping(value, key)
                for field, item in value.items():
                    if field in ('enable_upload_file', 'before_upload_file_zip', 'after_upload_file_delete') and not isinstance(item, bool):
                        raise ValidationError('upload_drive.' + field + ' 必须为布尔值')
                    if field in ('rclone_path', 'remote_dir', 'upload_adapter'):
                        _string(item, 'upload_drive.' + field)
            if key in ('filter_advertisement_list', 'replace_advertisement_list'):
                if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
                    raise ValidationError(key + ' 必须是字符串数组')
            if key in ('file_path_prefix', 'file_name_prefix', 'allowed_user_ids'):
                if not isinstance(value, list):
                    raise ValidationError(key + ' 必须是数组')
                if key == 'allowed_user_ids':
                    for item in value:
                        _integer(item, key, 1)
                else:
                    allowed = ('chat_title', 'media_datetime', 'media_type') if key == 'file_path_prefix' else ('message_id', 'file_name', 'caption')
                    if any(v not in allowed for v in value):
                        raise ValidationError(key + ' 包含无效字段')
        return patch

    def update_settings(self, patch, revision=None):
        patch = self._validate_settings(patch)
        with locked(self.lock_path):
            data, current = self._load()
            self._guard(revision, current)
            before = plain(data)
            _merge(data, patch)
            after = plain(data)
            changed = [k for k in after if k not in CHANNEL_SETTINGS and after.get(k) != before.get(k)]
            restart = [k for k in RESTART_FIELDS if k in changed] + sorted(set(changed) - set(RESTART_FIELDS))
            self._write(data)
            data, current = self._load()
            result = self._settings(data, current)
            result['restart_required'] = restart
            return result

    def _ensure_channels(self, data):
        changed = False
        if 'chat' not in data and data.get('chat_id'):
            item = {'chat_id': data['chat_id'], 'last_read_message_id': data.get('last_read_message_id', 0),
                    'ids_to_retry': data.get('ids_to_retry', [])}
            legacy_filter = data.get('download_filter')
            if isinstance(legacy_filter, Mapping):
                item['download_filter'] = legacy_filter.get(data['chat_id'], '')
            data['chat'] = [item]
            # Drop obsolete identity to prevent a deleted last channel being resurrected by legacy code.
            for key in ('chat_id', 'last_read_message_id', 'ids_to_retry'):
                data.pop(key, None)
            changed = True
        if 'chat' not in data or data['chat'] is None:
            data['chat'] = []
            changed = True
        if not isinstance(data['chat'], list):
            raise ValidationError('chat 必须是数组')
        identities = set()
        for item in data['chat']:
            _mapping(item, 'chat entry')
            channel_id = item.get('id')
            if not isinstance(channel_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,80}', channel_id) or channel_id in identities:
                item['id'] = 'ch_' + uuid.uuid4().hex
                changed = True
            identities.add(item['id'])
        return changed

    def _channel(self, item) -> dict:
        result = plain(item)
        try:
            result['chat_id'] = normalize_chat_id(result['chat_id'])
        except (ValidationError, KeyError):
            pass  # Existing upstream placeholder/custom IDs remain readable, not silently repaired.
        result.setdefault('title', '')
        problems = []
        for field in ('enabled', 'disabled', 'listen'):
            if field in result and not isinstance(result[field], bool):
                problems.append(field + ' 必须为布尔值')
        result['enabled'] = result.get('enabled', not result.get('disabled', False)) is True and result.get('disabled') is not True
        result['listen'] = result.get('listen', False) is True
        result['organizer'] = result.get('organizer') or ''
        try:
            options = channel_options(result, self.packages, self.plugin_state_dir)
            result['plugin_options'] = options
            for key, value in legacy_fields(self.packages).items():
                result[key] = value
            result.update(aliases(result['organizer'], options, self.packages))
        except (ValidationError, ValueError, TypeError) as exc:
            problems.append(str(exc))
            result['plugin_options'] = {}
            result.update(legacy_fields(self.packages))
        result.setdefault('authors', [])
        if not isinstance(result['authors'], list) or any(not isinstance(v, str) for v in result['authors']):
            problems.append('authors 必须是字符串数组')
            result['authors'] = []
        try:
            result.update(routing.configuration(result, self.packages, self.plugin_state_dir))
            if result['organizer_rules']:
                first = result['organizer_rules'][0]
                result.update(organizer=first['plugin_id'], authors=first['authors'], plugin_options=first['plugin_options'])
                result.update(aliases(first['plugin_id'], first['plugin_options'], self.packages))
            else:
                result.update(organizer='', plugin_options={})
        except (ValidationError, ValueError, TypeError) as exc:
            problems.append(str(exc))
        for field in ('organizer', 'output_dir', 'download_filter'):
            if result.get(field) is not None and not isinstance(result.get(field, ''), str):
                problems.append(field + ' 必须是字符串')
                result[field] = ''
        result['output_dir'] = result.get('output_dir') or ''
        result['download_filter'] = result.get('download_filter') or ''
        result.setdefault('media_types', [])
        if not isinstance(result['media_types'], list) or any(v not in MEDIA_TYPES for v in result['media_types']):
            problems.append('media_types 无效')
            result['media_types'] = []
        if problems:
            result['enabled'], result['listen'] = False, False
            result['validation_errors'] = problems
        return result

    def channels(self) -> list:
        with locked(self.lock_path):
            data, _ = self._load()
            if self._ensure_channels(data):
                self._write(data)
            return [self._channel(item) for item in data['chat']]

    def _media_types(self, value):
        if not isinstance(value, list) or any(not isinstance(v, str) or v not in MEDIA_TYPES for v in value):
            raise ValidationError('media_types 包含不支持的媒体类型')

    def _validate_path(self, value, name='output_dir', empty=True):
        _string(value, name, 4096, empty)
        if value and ('..' in Path(value.replace('\\', '/')).parts or any(ord(c) < 32 for c in value)):
            raise ValidationError(name + ' 不允许路径穿越或控制字符')

    def save_channel(self, patch, channel_id=None, revision=None) -> dict:
        _mapping(patch, 'channel')
        _json_value(patch)
        patch = copy.deepcopy(patch)
        # Internal creation policy: clients cannot opt legacy imports in or new tasks out.
        patch.pop('startup_history_policy', None)
        if 'id' in patch:
            if channel_id and patch['id'] != channel_id:
                raise ValidationError('频道 id 不可更改')
            if not channel_id:
                raise ValidationError('频道 id 由服务端生成')
            patch.pop('id')
        if 'chat_id' in patch:
            patch['chat_id'] = normalize_chat_id(patch['chat_id'])
        for key in ('enabled', 'listen', 'disabled'):
            if key in patch and not isinstance(patch[key], bool):
                raise ValidationError(key + ' 必须是布尔值')
        if 'disabled' in patch:
            if 'enabled' in patch and patch['enabled'] == patch['disabled']:
                raise ValidationError('enabled 与 disabled 相互矛盾')
            patch['enabled'] = not patch['disabled']
        if 'enabled' in patch:
            patch['disabled'] = not patch['enabled']
        if 'authors' in patch:
            authors = patch['authors']
            if not isinstance(authors, list) or len(authors) > 1000:
                raise ValidationError('authors 必须是作者名称数组')
            normalized = []
            for author in authors:
                _string(author, 'author', 200, empty=False)
                author = author.strip().lstrip('#').strip()
                if not author or any(ord(c) < 32 for c in author) or '/' in author or '\\' in author:
                    raise ValidationError('无效作者名称')
                if author not in normalized:
                    normalized.append(author)
            patch['authors'] = normalized
        if 'organizer' in patch:
            _string(patch['organizer'], 'organizer', 64)
            if patch['organizer'] and not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,63}', patch['organizer']):
                raise ValidationError('无效 organizer id')

        if 'title' in patch:
            _string(patch['title'], 'title', 500)
        if 'output_dir' in patch:
            self._validate_path(patch['output_dir'])
        if 'download_filter' in patch:
            validate_filter(patch['download_filter'])
        if 'media_types' in patch:
            self._media_types(patch['media_types'])
        for key in RUNTIME_FIELDS.intersection(patch):
            if key == 'last_read_message_id':
                _integer(patch[key], key)
            elif not isinstance(patch[key], list) or any(isinstance(v, bool) or not isinstance(v, int) or v <= 0 for v in patch[key]):
                raise ValidationError('ids_to_retry 必须是正整数数组')
        with locked(self.lock_path):
            data, current = self._load()
            self._guard(revision, current)
            self._ensure_channels(data)
            existing = next((c for c in data['chat'] if c['id'] == channel_id), None) if channel_id else None
            if channel_id and existing is None:
                raise NotFoundError('频道不存在')
            if existing is None:
                if 'chat_id' not in patch:
                    raise ValidationError('缺少 chat_id')
                existing = {'id': 'ch_' + uuid.uuid4().hex, 'chat_id': patch['chat_id'], 'enabled': True,
                            'startup_history_policy': 'explicit_only', 'listen': False, 'organizer': '', 'plugin_options': {},
                            'authors': [], 'output_dir': '', 'download_filter': '', 'media_types': []}
                data['chat'].append(existing)
            patch = channel_patch(existing, patch, self.packages, self.plugin_state_dir)
            patch = routing.channel_patch(existing, patch, self.packages, self.plugin_state_dir)
            chat_id = patch.get('chat_id', existing['chat_id'])
            for other in data['chat']:
                if other['id'] != existing['id'] and str(self._channel(other).get('chat_id')) == str(chat_id):
                    raise ConflictError('该 Telegram 频道已存在')
            # Both are fully validated canonical values, not recursive patches.
            # An empty options object must remove the prior plugin's keys.
            for key in ('plugin_options', 'organizer_rules'):
                if key in patch:
                    existing[key] = copy.deepcopy(patch[key])
            _merge(existing, patch)
            self._write(data)
            return self._channel(existing)

    def delete_channel(self, channel_id, revision=None):
        with locked(self.lock_path):
            data, current = self._load()
            self._guard(revision, current)
            self._ensure_channels(data)
            indices = [i for i, c in enumerate(data['chat']) if c['id'] == channel_id]
            if not indices:
                raise NotFoundError('频道不存在')
            del data['chat'][indices[0]]
            self._write(data)

    def merge_runtime(self, snapshot, *, require_identity=False):
        """Merge runtime fields; opt-in Application requires both ID and chat.

        The default retains legacy chat-only and ID-only callers. Strict writers
        must pin their ID at startup, never resolve it from the current chat.
        """
        _mapping(snapshot, 'runtime snapshot')
        updates = snapshot.get('chat', [])
        if not isinstance(updates, list):
            raise ValidationError('runtime chat 必须是数组')
        with locked(self.lock_path):
            data, _ = self._load()
            self._ensure_channels(data)
            for update in updates:
                _mapping(update, 'runtime channel')
                if require_identity and (not update.get('id') or 'chat_id' not in update):
                    continue
                current = next((c for c in data['chat'] if
                    (update.get('id') and c['id'] == update['id']) or
                    (not update.get('id') and str(self._channel(c).get('chat_id')) == str(update.get('chat_id')))), None)
                if current is None or ('chat_id' in update and
                        str(self._channel(current).get('chat_id')) != str(update['chat_id'])):
                    continue
                if 'last_read_message_id' in update:
                    _integer(update['last_read_message_id'], 'last_read_message_id')
                    current['last_read_message_id'] = max(int(current.get('last_read_message_id', 0)), update['last_read_message_id'])
                if 'ids_to_retry' in update:
                    ids = update['ids_to_retry']
                    if not isinstance(ids, list) or any(isinstance(i, bool) or not isinstance(i, int) or i <= 0 for i in ids):
                        raise ValidationError('ids_to_retry 必须是正整数数组')
                    current['ids_to_retry'] = ids
            self._write(data)
            return plain(data)
