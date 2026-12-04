"""One ordered first-match contract shared by HTTP preview and Telegram ingress."""
import copy
from datetime import datetime
import re
from types import SimpleNamespace
import uuid

from organizer.errors import RuleMatchSkip
from .errors import ValidationError, UnavailableError
from .plugin_options import bounded_options, channel_options, aliases

_PLUGIN = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,63}\Z')
_ROUTE = re.compile(r'[A-Za-z0-9_.-]{1,80}\Z')


def authors(value):
    if not isinstance(value, list) or len(value) > 1000:
        raise ValidationError('authors 必须是有限作者名称数组')
    result = []
    for item in value:
        if not isinstance(item, str) or len(item) > 200:
            raise ValidationError('无效作者名称')
        item = item.strip().lstrip('#').strip()
        if not item or any(ord(c) < 32 or c in '/\\' for c in item):
            raise ValidationError('无效作者名称')
        if item not in result:
            result.append(item)
    return result


def configuration(channel, catalog=None, state_dir=None, *, generate=False, frozen=False):
    """Normalize without writing; legacy records remain legacy on disk."""
    mode = channel.get('routing_mode', 'single')
    if mode not in ('single', 'first_match'):
        raise ValidationError('routing_mode 必须为 single 或 first_match')
    if 'organizer_rules' not in channel:
        identifier = channel.get('organizer') or ''
        raw = ([dict(id='legacy-' + identifier, plugin_id=identifier, enabled=True,
                     authors=channel.get('authors', []), plugin_options=channel_options(channel, catalog, state_dir))]
               if identifier else [])
    else:
        raw = channel['organizer_rules']
    if not isinstance(raw, list) or len(raw) > 8 or (mode == 'first_match' and not raw):
        raise ValidationError('有序规则最多 8 项；first_match 至少选择一项')
    if mode == 'single' and len(raw) > 1:
        raise ValidationError('single 模式只允许一条规则')
    result, ids, plugins = [], set(), set()
    for item in raw:
        allowed = {'id', 'plugin_id', 'enabled', 'authors', 'plugin_options'} | ({'plugin_version'} if frozen else set())
        if not isinstance(item, dict) or set(item) - allowed:
            raise ValidationError('规则项包含不支持的字段')
        plugin = item.get('plugin_id')
        if not isinstance(plugin, str) or not _PLUGIN.fullmatch(plugin):
            raise ValidationError('无效规则 plugin_id')
        identifier = item.get('id')
        if identifier is None:
            identifier = 'route_' + uuid.uuid4().hex if generate else 'legacy-' + plugin
        if not isinstance(identifier, str) or not _ROUTE.fullmatch(identifier) or identifier in ids or plugin in plugins:
            raise ValidationError('规则 ID 和插件不能重复，ID 必须为安全 ASCII 标识')
        enabled = item.get('enabled', True)
        if type(enabled) is not bool:
            raise ValidationError('规则 enabled 必须为布尔值')
        options = (bounded_options(item.get('plugin_options', {})) if frozen else
                   channel_options({'organizer': plugin, 'plugin_options': item.get('plugin_options', {})}, catalog, state_dir))
        rule = dict(id=identifier, plugin_id=plugin, enabled=enabled,
                    authors=authors(item.get('authors', [])), plugin_options=options)
        if frozen and 'plugin_version' in item:
            version = item['plugin_version']
            if type(version) is not int or version < 1:
                raise ValidationError('无效固定规则版本')
            rule['plugin_version'] = version
        result.append(rule)
        ids.add(identifier)
        plugins.add(plugin)
    return {'routing_mode': mode, 'organizer_rules': result}


def channel_patch(existing, patch, catalog=None, state_dir=None):
    """Project first entry only for old clients; do not share per-rule drafts."""
    combined = copy.deepcopy(dict(existing))
    combined.update(patch)
    explicit = 'organizer_rules' in patch
    if not explicit:
        switched = 'organizer' in patch and patch['organizer'] != (existing.get('organizer') or '')
        if switched or existing.get('routing_mode', 'single') == 'single':
            combined.pop('organizer_rules', None)
            if switched:
                combined['routing_mode'] = patch.get('routing_mode', 'single')
                combined['authors'] = patch.get('authors', [])
                combined['plugin_options'] = patch.get('plugin_options', {})
        elif any(key in patch for key in ('authors', 'plugin_options')):
            rules = copy.deepcopy(combined.get('organizer_rules', []))
            if rules:
                for key in ('authors', 'plugin_options'):
                    if key in patch:
                        rules[0][key] = patch[key]
            combined['organizer_rules'] = rules
    normalized = configuration(combined, catalog, state_dir, generate=True)
    rules = normalized['organizer_rules']
    if explicit and 'organizer' in patch and patch['organizer'] != (rules[0]['plugin_id'] if rules else ''):
        raise ValidationError('organizer 与有序规则首项冲突')
    first = rules[0] if rules else None
    projection = dict(organizer=first['plugin_id'] if first else '',
                      authors=first['authors'] if first else [],
                      plugin_options=first['plugin_options'] if first else {})
    projection.update(aliases(projection['organizer'], projection['plugin_options'], catalog))
    result = dict(patch, **normalized, **projection)
    if normalized['routing_mode'] == 'single' and not explicit:
        # Preserve legacy overrides rather than materializing live package
        # defaults into configuration. Only queued jobs freeze effective values.
        result['authors'] = authors(combined.get('authors', []))
        result['plugin_options'] = bounded_options(combined.get('plugin_options', {})) if first else {}
        if 'organizer_rules' not in existing:
            result.pop('organizer_rules', None)
        elif first:
            result['organizer_rules'][0]['plugin_options'] = result['plugin_options']
        for key, value in aliases(result['organizer'], projection['plugin_options'], catalog).items():
            if key in patch:
                result[key] = patch[key]
            elif key not in existing:
                result.pop(key, None)
    if not first:
        result['authors'] = authors(combined.get('authors', []))
    return result


def freeze(channel, engine, catalog=None, *, latest=False):
    result = copy.deepcopy(dict(channel))
    normalized = configuration(channel, catalog, frozen=True)
    for rule in normalized['organizer_rules']:
        if latest or 'plugin_version' not in rule:
            saved = engine.plugins.get(rule['plugin_id'])
            rule['plugin_version'] = saved['version']
            if normalized['routing_mode'] == 'first_match' and rule['enabled'] and saved.get('supports_match') is not True:
                raise ValidationError('多规则分流要求规则提供 match：' + rule['plugin_id'])
    result.update(normalized)
    return result


def execution_options(message, rule):
    result = bounded_options(rule.get('plugin_options', {}))
    result.update(plugin_version=rule['plugin_version'], authors=list(rule.get('authors', [])),
                  expected_media_count=len(message.get('media', [])),
                  expected_media_ids=[entry['id'] for entry in message.get('media', [])])
    return result


def filter_accepts(channel, message, application=None):
    expression = channel.get('download_filter') or ''
    if not expression.strip():
        return True
    if application is None or not callable(getattr(application, 'exec_filter', None)):
        raise UnavailableError('配置了下载过滤器，但没有兼容过滤执行器')
    from utils.meta_data import MetaData
    when = message.get('date')
    try:
        when = datetime.fromisoformat(str(when).replace('Z', '+00:00')) if when else None
    except ValueError:
        when = None
    # Evaluate the same expression on every album descriptor, not only its cover.
    accepted = False
    for entry in message.get('media', []) or [{}]:
        metadata = MetaData()
        metadata.message_caption = str(message.get('caption') or '')
        metadata.message_id = int(message.get('message_id') or 0)
        metadata.message_date = when
        metadata.media_file_name = str(entry.get('file_name') or '')
        metadata.media_file_size = entry.get('size')
        metadata.media_type = entry.get('type')
        mime = str(entry.get('mime_type') or '')
        metadata.file_extension = mime.split('/', 1)[-1] if '/' in mime else ''
        try:
            accepted = bool(application.exec_filter(SimpleNamespace(download_filter=expression), metadata)) or accepted
        except Exception:
            raise ValidationError('下载过滤器执行失败') from None
    return accepted


def select(engine, channel, message):
    """Only unmatched continues; errors and explicit rejections never fall back."""
    frozen = freeze(channel, engine, getattr(engine, 'packages', None))
    trace = []
    for rule in frozen['organizer_rules']:
        if not rule['enabled']:
            trace.append(dict(rule_id=rule['id'], plugin_id=rule['plugin_id'], status='disabled', reason='规则已停用'))
            continue
        options = execution_options(message, rule)
        decision = engine.match(rule['plugin_id'], message, options)
        if decision['status'] == 'unsupported':
            if frozen['routing_mode'] == 'first_match':
                raise ValidationError('规则不支持显式 match：' + rule['plugin_id'])
            decision = dict(status='matched', reason='兼容单规则')
        row = dict(decision, rule_id=rule['id'], plugin_id=rule['plugin_id'], plugin_version=rule['plugin_version'])
        if row['status'] == 'unmatched':
            trace.append(row)
            continue
        if row['status'] == 'matched':
            try:
                preview = engine.preview(rule['plugin_id'], message, options)
            except RuleMatchSkip as exc:
                row.update(exc.decision)
                trace.append(row)
                return dict(row, trace=trace)
            row['metadata'] = preview.get('metadata', {})
            author = str(row['metadata'].get('author') or '').strip().lstrip('#').strip()
            if rule['authors'] and author not in rule['authors']:
                row.update(status='rejected', reason='作者不在允许列表')
            allowed = channel.get('media_types') or []
            required = set(preview.get('required_media', [entry['id'] for entry in message.get('media', [])]))
            if allowed and any(entry['id'] in required and entry['type'] not in allowed for entry in message.get('media', [])):
                row.update(status='rejected', reason='媒体类型限制排除了规则必需的媒体')
        trace.append(row)
        return dict(row, trace=trace)
    return dict(status='unmatched', reason='没有启用规则或全部格式未匹配', trace=trace)
