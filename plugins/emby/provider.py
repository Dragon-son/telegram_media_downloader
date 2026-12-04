"""Emby archive owner hooks; host-facing data remains provider-neutral."""
from collections.abc import Mapping

from organizer_control.errors import ValidationError
from .api import _source_message_link
from .schemas import archive as archive_schema
from .schemas import options as option_schema

preserved_text_roles = ('nfo',)


def merge_archive_text(role, generated, existing):
    from .nfo import merge_rule_nfo
    return merge_rule_nfo(generated, existing) if role == 'nfo' else generated


def default_options():
    return dict(option_schema.DEFAULT_OPTIONS)


def validate_options(options):
    try:
        return option_schema.validate(options)
    except ValueError as exc:
        raise ValidationError(str(exc)) from exc


def channel_options(channel):
    """Read only this provider's fields, retaining the legacy rating alias."""
    value = channel.get('plugin_options')
    if value is None:
        value = {}
    if not isinstance(value, Mapping):
        raise ValidationError('Emby plugin_options 必须是对象')
    options = dict(value)
    if 'rating' not in options and 'rating' in channel:
        options['rating'] = channel['rating']
    return validate_options(options)


def project_archive(item, source, context):
    """Build the v1 card projection; an absent poster does not hide a work."""
    if not isinstance(item, Mapping) or not isinstance(context, Mapping):
        raise ValueError('invalid Emby archive projection input')
    metadata = item.get('metadata')
    if metadata is None:
        metadata = {}
    if not isinstance(metadata, Mapping):
        raise ValueError('legacy Emby metadata must be an object')
    title, author, plot = (item.get('title', ''), item.get('author', ''), item.get('plot', ''))
    if any(not isinstance(value, str) for value in (title, author, plot)):
        raise ValueError('invalid Emby card text')
    poster_url = context.get('poster_url')
    if poster_url is not None and not isinstance(poster_url, str):
        raise ValueError('invalid Emby poster URL')
    # Keep rule-owned metadata intact under a separate namespace. The host stores
    # this projection as a generated view and never uses it as deletion authority.
    migrated = archive_schema.migrate_archive(dict(metadata))
    normalized_metadata = {key: value for key, value in migrated.items() if key != 'schema_version'}
    chat_title = source.get('chat_title')
    if not isinstance(chat_title, str) or not chat_title.strip():
        chat_title = str(source.get('chat_id') or '')
    projection = {
        'schema_version': 1,
        'card': {
            'kind': 'emby', 'title': title, 'author': author, 'plot': plot,
            'rating': normalized_metadata.get('rating', ''),
            'metadata': normalized_metadata,
        },
        'compatibility': {
            'title': title, 'author': author, 'plot': plot, 'poster_url': poster_url,
            'source_chat_title': chat_title,
            'source_chat_id': source.get('chat_id'),
            'source_message_id': source.get('message_id'),
            'source_message_url': _source_message_link(source),
            'reaction_counts': source.get('reaction_counts'),
            'reaction_counts_checked_at': source.get('reaction_counts_checked_at'),
        },
    }
    try:
        return archive_schema.validate(projection)
    except ValueError as exc:
        raise ValidationError(str(exc)) from exc


def archive_action(service, job_id, index, action, body=None):
    """Dispatch only explicitly owned Emby actions; payloads never carry paths."""
    if action != 'refresh_reactions':
        raise ValidationError('不支持的 Emby 归档动作')
    if body is not None:
        if not isinstance(body, Mapping) or body:
            raise ValidationError('反应刷新不接受客户端路径或参数')
    from . import api
    return api.refresh_reactions(service, job_id, index)


def archive_query_value(entry, key):
    """Plugin-local metrics; missing data is not a real zero."""
    data = entry.get('plugin_data') or {}
    compatibility = data.get('compatibility') or {}
    counts = compatibility.get('reaction_counts', entry.get('reaction_counts'))
    known = (isinstance(counts, list) and len(counts) <= 100 and all(
        isinstance(x, dict) and type(x.get('count')) is int and x['count'] >= 0 for x in counts))
    if key == 'total_reactions':
        return sum(x['count'] for x in counts) if known else None
    if key == 'reaction_state':
        return 'known' if known else 'unknown'
    if key == 'rating':
        return str((data.get('card') or {}).get('rating') or '')
    return None


def archive_batch_item(service, entry, action, cache):
    """Refresh one work; share a validated source read across sibling works."""
    if action != 'refresh_reactions':
        raise ValidationError('不支持的 Emby 批量动作')
    from . import api
    _job, _source, chat_id, message_id = api._validated_source(service, entry['job_id'], entry['index'])
    rule_id = (_job.get('result') or {}).get('plugin_id', _job.get('plugin_id'))
    versions = cache.setdefault('_rule_versions', {})
    if rule_id not in versions:
        versions[rule_id] = service.latest_archive_rule(entry['job_id'])
    version = versions[rule_id]
    key = (chat_id, message_id)
    if key not in cache:
        callback = getattr(service.runtime, 'refresh_archive_reactions', None) if service.runtime else None
        if not callable(callback):
            from organizer_control.errors import UnavailableError
            raise UnavailableError('Telegram 运行时未连接')
        value = callback(entry['job_id'], entry['index'])
        # Cache only a validated response, but keep it if this work's NFO/index
        # update fails: sibling works reuse the one source request safely.
        api._validate_reaction_snapshot(service, entry['job_id'], entry['index'], value, expected_source=key)
        cache[key] = value
        api.persist_reactions(service, entry['job_id'], entry['index'], value, expected_source=key, plugin_version=version)
    else:
        api.persist_reactions(service, entry['job_id'], entry['index'], cache[key], expected_source=key, plugin_version=version)
    return {'status': 'succeeded'}
