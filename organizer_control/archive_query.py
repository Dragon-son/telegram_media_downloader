"""Bounded, package-extensible archive queries over verified local metadata only."""
from collections.abc import Mapping
from datetime import datetime, timezone
import math
import re

from .errors import ValidationError, UnavailableError

ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,63}\Z')
SOURCE_LABELS = {'channel': '频道', 'group': '群组', 'private': '个人', 'bot': '机器人', 'unknown': '未知来源类型'}
BASE_SORTS = [{'id': 'archived_at', 'label': '归档时间', 'type': 'number'},
              {'id': 'media_size', 'label': '媒体文件总大小', 'type': 'number'}]
BASE_SEARCH = [{'id': 'all', 'label': '全部可搜索信息'}, {'id': 'title', 'label': '作品标题'},
               {'id': 'author', 'label': '作者'}, {'id': 'filename', 'label': '文件名'},
               {'id': 'identifier', 'label': '作品/规则标识'}]
KINDS = ('search_fields', 'filters', 'sorts', 'actions')


def source_type(value):
    value = str(getattr(value, 'value', value) or '').lower().rsplit('.', 1)[-1]
    return {'supergroup': 'group', 'chat': 'group', 'user': 'private', 'dm': 'private'}.get(value, value) if value else 'unknown'


def timestamp(value):
    try:
        if not isinstance(value, str) or len(value) > 64:
            return None
        stamp = datetime.fromisoformat(value.replace('Z', '+00:00'))
        return stamp.replace(tzinfo=stamp.tzinfo or timezone.utc).timestamp()
    except (ValueError, OverflowError, OSError):
        return None


def archive_metadata(job, item, record, source):
    """Never stat client paths or scan media contents to answer a list query."""
    message = (job.get('payload') or {}).get('message') or {}
    raw_type = source.get('chat_type') or message.get('chat_type')
    kind = source_type(raw_type)
    chat = source.get('chat_id')
    if kind not in SOURCE_LABELS:
        kind = 'unknown'

    files = record.get('files', item.get('files'))
    media = [f for f in files if isinstance(f, dict) and f.get('media_id') is not None] if isinstance(files, list) else None
    size = (sum(f['size'] for f in media) if media is not None and all(type(f.get('size')) is int and f['size'] >= 0 for f in media) else None)
    names = [str(f.get('relative_path') or f.get('path') or '').replace('\\', '/').rsplit('/', 1)[-1] for f in files if isinstance(f, dict)] if isinstance(files, list) else []
    return {'source_type': kind, 'source_id': str(chat) if type(chat) in (int, str) and not isinstance(chat, bool) else '',
            'source_title': str(source.get('chat_title') or message.get('chat_title') or chat or '未知来源')[:512],
            'archived_at': job.get('created_at'), 'media_size': size, 'filenames': names[:512]}


def capabilities(service):
    result = {'search_fields': list(BASE_SEARCH), 'sorts': list(BASE_SORTS), 'filters': [], 'actions': [], 'unavailable': []}
    for descriptor in service.packages.list():
        owner = descriptor['id']
        try:
            package = service.packages.get(owner)
            declared = package.manifest.get('archive_query')
            if declared is None:
                continue
            if not isinstance(declared, dict) or set(declared) - set(KINDS):
                raise ValueError('invalid query declaration')
            hooks = package.hooks
            metric = getattr(hooks, 'archive_query_value', None)
            action = getattr(hooks, 'archive_batch_item', None)
            additions = {kind: [] for kind in KINDS}
            seen = set()
            for kind in KINDS:
                values = declared.get(kind, [])
                if not isinstance(values, list) or len(values) > 32:
                    raise ValueError('too many capabilities')
                for spec in values:
                    if not isinstance(spec, dict) or not isinstance(spec.get('id'), str) or not ID.fullmatch(spec['id']):
                        raise ValueError('invalid capability ID')
                    key = (kind, spec['id'])
                    if key in seen:
                        raise ValueError('duplicate capability')
                    seen.add(key)
                    if not isinstance(spec.get('label'), str) or not 0 < len(spec['label']) <= 128:
                        raise ValueError('invalid capability label')
                    if not callable(action if kind == 'actions' else metric):
                        raise ValueError('missing provider hook')
                    row = {'id': owner + ':' + spec['id'], 'local_id': spec['id'], 'plugin_id': owner,
                           'plugin_name': str(package.manifest.get('name') or owner)[:128], 'label': spec['label']}
                    if kind != 'actions':
                        value_type = spec.get('type', 'text' if kind == 'search_fields' else 'number')
                        if value_type not in ('text', 'number', 'select', 'boolean'):
                            raise ValueError('invalid metric type')
                        row['type'] = value_type
                    if kind == 'filters' and row['type'] == 'select':
                        choices = spec.get('options', [])
                        if not isinstance(choices, list) or len(choices) > 100:
                            raise ValueError('invalid filter choices')
                        row['options'] = []
                        for choice in choices:
                            if not isinstance(choice, dict) or not isinstance(choice.get('value'), str) or not isinstance(choice.get('label'), str) or len(choice['value']) > 128 or len(choice['label']) > 128:
                                raise ValueError('invalid filter choice')
                            row['options'].append({'value': choice['value'], 'label': choice['label']})
                    if kind == 'actions':
                        row.update(scope='plugin_all', description=str(spec.get('description') or '')[:512])
                    additions[kind].append(row)
            for kind in KINDS:
                result[kind].extend(additions[kind])
        except Exception:
            result['unavailable'].append({'plugin_id': owner, 'message': '插件查询或功能扩展不可用，基础查询仍可使用'})
    return result


def metric(service, entry, spec):
    if entry.get('plugin_id') != spec.get('plugin_id') or not entry.get('plugin_actions_supported'):
        return None
    try:
        package = service.packages.get(spec['plugin_id'])
        callback = getattr(package.hooks, 'archive_query_value', None)
        if not callable(callback):
            return None
        value = callback(entry, spec['local_id'])
        if value is None:
            return None
        if spec['type'] == 'number':
            return value if finite_number(value) else None
        if spec['type'] == 'boolean':
            return value if type(value) is bool else None
        return value[:65536] if isinstance(value, str) else None
    except Exception:
        return None


def finite_number(value):
    try:
        return type(value) in (int, float) and math.isfinite(value) and abs(value) <= 1e100
    except (OverflowError, ValueError):
        return False


def _choices(value, field):
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > 100 or any(not isinstance(x, str) or not x or len(x) > 128 or '\x00' in x for x in value):
        raise ValidationError(field + ' 必须是有限字符串数组')
    return list(dict.fromkeys(value))


def validate(query, caps):
    if query is None:
        query = {}
    if not isinstance(query, Mapping) or set(query) - {'q', 'search_field', 'sort', 'direction', 'source_types', 'source_ids', 'plugin_ids', 'rule_ids', 'plugin_filters'}:
        raise ValidationError('不支持的归档查询字段')
    q = query.get('q', '')
    if not isinstance(q, str) or len(q.encode('utf-8')) > 1024 or '\x00' in q:
        raise ValidationError('搜索词最多 1024 字节')
    result = {'q': q.strip(), 'search_field': query.get('search_field', 'all'),
              'sort': query.get('sort', 'archived_at'), 'direction': query.get('direction', 'desc')}
    for field, kind in (('search_field', 'search_fields'), ('sort', 'sorts')):
        if not isinstance(result[field], str) or not any(x['id'] == result[field] for x in caps[kind]):
            raise ValidationError('无效或不可用的归档' + field)
    if result['direction'] not in ('asc', 'desc'):
        raise ValidationError('排序方向必须为 asc 或 desc')
    for field in ('source_types', 'source_ids', 'plugin_ids', 'rule_ids'):
        result[field] = _choices(query.get(field), field)
    if any(x not in SOURCE_LABELS for x in result['source_types']):
        raise ValidationError('无效来源类型')
    filters = query.get('plugin_filters', {})
    if not isinstance(filters, dict) or len(filters) > 32:
        raise ValidationError('插件筛选必须是有限对象')
    known = {x['id']: x for x in caps['filters']}
    normalized = {}
    for key, value in filters.items():
        spec = known.get(key)
        if spec is None:
            raise ValidationError('插件筛选不存在或不可用')
        if spec['type'] == 'number':
            if not isinstance(value, dict) or not value or set(value) - {'min', 'max'} or any(not finite_number(v) for v in value.values()):
                raise ValidationError('数值筛选需提供有限 min/max')
            if value.get('min', -math.inf) > value.get('max', math.inf):
                raise ValidationError('筛选最小值不能大于最大值')
        elif spec['type'] == 'select':
            value = _choices(value, key)
            if not value or any(x not in {o['value'] for o in spec['options']} for x in value):
                raise ValidationError('无效插件筛选选项')
        elif spec['type'] == 'boolean':
            if type(value) is not bool:
                raise ValidationError('插件筛选需布尔值')
        elif not isinstance(value, str) or len(value) > 512:
            raise ValidationError('插件文字筛选无效')
        normalized[key] = value
    result['plugin_filters'] = normalized
    return result


def _base_text(entry, field):
    if field == 'title':
        return str(entry.get('title') or '')
    if field == 'author':
        return str(entry.get('author') or '')
    if field == 'filename':
        return ' '.join(entry.get('filenames') or [])
    if field == 'identifier':
        return ' '.join(str(entry.get(k) or '') for k in ('archive_id', 'plugin_id', 'plugin_name', 'rule_id', 'rule_name'))
    return ' '.join((_base_text(entry, x) for x in ('title', 'author', 'filename', 'identifier'))) + ' ' + str(entry.get('plot') or '') + ' ' + str(entry.get('source_title') or '')


def apply(service, entries, query, caps):
    query = validate(query, caps)
    searches = {x['id']: x for x in caps['search_fields'] if 'plugin_id' in x}
    filters = {x['id']: x for x in caps['filters']}
    def matches(entry):
        for field, actual in (('source_types', entry.get('source_type')), ('source_ids', entry.get('source_id')),
                              ('plugin_ids', entry.get('plugin_id') or '__unassociated__'), ('rule_ids', entry.get('rule_id'))):
            if query[field] and actual not in query[field]:
                return False
        if query['q']:
            key = query['search_field']
            if key in searches:
                text = metric(service, entry, searches[key]) or ''
            else:
                text = _base_text(entry, key)
                if key == 'all':
                    text += ' ' + ' '.join(str(metric(service, entry, spec) or '') for spec in searches.values())
            if query['q'].casefold() not in str(text).casefold():
                return False
        for key, condition in query['plugin_filters'].items():
            spec = filters[key]
            value = metric(service, entry, spec)
            if value is None:
                return False
            if spec['type'] == 'number' and ((('min' in condition) and value < condition['min']) or (('max' in condition) and value > condition['max'])):
                return False
            if spec['type'] == 'select' and value not in condition:
                return False
            if spec['type'] == 'boolean' and value != condition:
                return False
            if spec['type'] == 'text' and str(condition).casefold() not in str(value).casefold():
                return False
        return True
    selected = [entry for entry in entries if matches(entry)]
    sort_spec = next(x for x in caps['sorts'] if x['id'] == query['sort'])
    def sort_value(entry):
        if 'plugin_id' in sort_spec:
            return metric(service, entry, sort_spec)
        if query['sort'] == 'archived_at':
            return timestamp(entry.get('archived_at'))
        return entry.get('media_size')
    selected.sort(key=lambda x: x['archive_id'])
    known, unknown = [], []
    for entry in selected:
        value = sort_value(entry)
        (unknown if value is None else known).append((entry, value))
    known.sort(key=lambda pair: pair[1], reverse=query['direction'] == 'desc')
    return [x[0] for x in known + unknown], query


def options(service, entries, caps):
    rules = []
    try:
        rules = [{'id': x['id'], 'label': str(x.get('name') or x['id']), 'plugin_id': x.get('package_id')}
                 for x in service.plugins()]
    except Exception:
        pass
    sources = {}
    for entry in entries:
        key = entry.get('source_id')
        if key:
            sources[key] = {'id': key, 'label': entry.get('source_title') or key, 'source_type': entry.get('source_type', 'unknown')}
    return {'source_types': [{'id': k, 'label': v} for k, v in SOURCE_LABELS.items()],
            'sources': sorted(sources.values(), key=lambda x: (x['label'], x['id'])),
            'plugins': [{'id': d['id'], 'label': d.get('name') or d['id']} for d in service.packages.list()] + [{'id': '__unassociated__', 'label': '未知/未关联插件'}],
            'rules': rules, **caps}
