"""Emby archive actions using only the host's bound Telegram transport."""
import re
from datetime import datetime
from urllib.parse import urlsplit, urlunsplit
from organizer_control.archives import archive_item
from organizer_control.errors import ConflictError, NotFoundError, UnavailableError, ValidationError


def _source_message_link(source):
    value = source.get('source_url')
    if isinstance(value, str):
        try:
            url = urlsplit(value)
            if (url.scheme in ('https', 'http') and url.hostname in ('t.me', 'telegram.me')
                    and not url.username and not url.password and not url.port
                    and url.path.startswith('/') and '?' not in url.path and '#' not in url.path):
                return urlunsplit(('https', 't.me', url.path, '', ''))
        except ValueError:
            pass
    chat_id, message_id = source.get('chat_id'), source.get('message_id')
    match = re.fullmatch(r'-100([0-9]+)', str(chat_id))
    if match and type(message_id) is int and message_id > 0:
        return 'https://t.me/c/{}/{}'.format(match.group(1), message_id)
    return None


def _validated_source(service, job_id, index, expected_source=None):
    job = service.jobs.get(job_id)
    result = job.get('result') or {}
    items = result.get('items') if isinstance(result, dict) else None
    if (job.get('status') != 'completed' or not isinstance(items, list)
            or type(index) is not int or not 0 <= index < len(items)
            or not isinstance(items[index], dict) or items[index].get('archive_deleted')):
        raise NotFoundError('归档作品不存在或已删除')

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
    if expected_source is not None and expected_source != (chat_id, message_id):
        raise ConflictError('读取期间归档来源已变化，未更新反应数量')
    _item, _root, _record = archive_item(job, index, service.config.read())
    return job, source, chat_id, message_id


def refresh_reactions(service, job_id, index):
    """Refresh and verify the source snapshot, then return the persisted readback."""
    if type(index) is not int or index < 0:
        raise ValidationError('归档序号必须是非负整数')
    job, source, chat_id, message_id = _validated_source(service, job_id, index)
    callback = getattr(service.runtime, 'refresh_archive_reactions', None) if service.runtime else None
    if not callable(callback):
        raise UnavailableError('Telegram 运行时未连接，暂时无法刷新反应数量')
    value = callback(job_id, index)
    return persist_reactions(service, job_id, index, value, expected_source=(chat_id, message_id))


def persist_reactions(service, job_id, index, value, expected_source=None):
    """The same guarded write/readback applies to single and collection actions."""
    job, source, chat_id, message_id = _validated_source(service, job_id, index, expected_source)
    if not isinstance(value, dict):
        raise UnavailableError('Telegram 运行时返回了无效的反应数据')
    if (type(value.get('chat_id')) is not int or type(value.get('message_id')) is not int
            or value['chat_id'] != chat_id or value['message_id'] != message_id):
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
    try:
        if not isinstance(checked_at, str) or not checked_at or len(checked_at) > 64:
            raise ValueError('invalid timestamp')
        parsed = datetime.fromisoformat(checked_at.replace('Z', '+00:00'))
        if parsed.tzinfo is None:
            raise ValueError('timestamp needs timezone')
    except ValueError as exc:
        raise UnavailableError('Telegram 返回了无效的反应读取时间') from exc
    chat_title = value.get('chat_title')
    if not isinstance(chat_title, str) or not chat_title.strip() or len(chat_title.encode('utf-8')) > 512:
        chat_title = source.get('chat_title')
        if not isinstance(chat_title, str) or not chat_title.strip() or len(chat_title.encode('utf-8')) > 512:
            chat_title = str(chat_id)
    updates = {'reaction_counts': counts, 'reaction_counts_checked_at': checked_at,
               'chat_title': chat_title}
    if value.get('chat_type') in ('channel', 'group', 'private', 'bot'):
        updates['chat_type'] = value['chat_type']
    source_url = _source_message_link(value)
    if source_url:
        updates['source_url'] = source_url
    service.jobs.update_archive_reactions(
        job_id, index, expected_chat_id=chat_id, expected_message_id=message_id,
        source_updates=updates)
    saved = service.jobs.get(job_id)
    stored_source = (saved.get('result') or {}).get('source') or {}
    if (stored_source.get('reaction_counts') != counts
            or stored_source.get('reaction_counts_checked_at') != checked_at
            or type(stored_source.get('chat_id')) not in (int, str)
            or type(stored_source.get('message_id')) not in (int, str)
            or str(stored_source.get('chat_id')) != str(chat_id)
            or str(stored_source.get('message_id')) != str(message_id)):
        raise UnavailableError('反应数量已读取，但持久化读回不一致')
    return {'job_id': job_id, 'index': index,
            'source_chat_title': stored_source.get('chat_title') or str(chat_id),
            'source_chat_id': chat_id, 'source_message_id': message_id,
            'source_message_url': _source_message_link(stored_source),
            'reaction_counts': stored_source.get('reaction_counts'),
            'reaction_counts_checked_at': stored_source.get('reaction_counts_checked_at')}
