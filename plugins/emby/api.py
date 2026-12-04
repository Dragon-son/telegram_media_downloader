"""Emby archive actions using only the host's bound Telegram transport."""
import hashlib
import re
from contextlib import contextmanager, ExitStack
from datetime import datetime
from urllib.parse import urlsplit, urlunsplit
from organizer._filesystem import SecureFS
from organizer_control.archives import archive_item, deletion_target
from organizer_control.errors import ConflictError, NotFoundError, UnavailableError, ValidationError
from .nfo import MAX_NFO_BYTES, set_direct_rating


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
    job = service._sync_archive_job(service.jobs.get(job_id))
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
    version = service.latest_archive_rule(job_id)
    callback = getattr(service.runtime, 'refresh_archive_reactions', None) if service.runtime else None
    if not callable(callback):
        raise UnavailableError('Telegram 运行时未连接，暂时无法刷新反应数量')
    value = callback(job_id, index)
    return persist_reactions(service, job_id, index, value, expected_source=(chat_id, message_id), plugin_version=version)


def _validate_reaction_snapshot(service, job_id, index, value, expected_source=None):
    """Validate a fetched response before it can be cached or persisted."""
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
    try:
        valid_title = isinstance(chat_title, str) and bool(chat_title.strip()) and len(chat_title.encode('utf-8')) <= 512
    except UnicodeEncodeError:
        valid_title = False
    if not valid_title:
        chat_title = source.get('chat_title')
        try:
            valid_title = isinstance(chat_title, str) and bool(chat_title.strip()) and len(chat_title.encode('utf-8')) <= 512
        except UnicodeEncodeError:
            valid_title = False
        if not valid_title:
            chat_title = str(chat_id)
    return (job, source, chat_id, message_id, counts, checked_at, chat_title,
            _source_message_link(value))


def _safe_relative_path(value):
    if not isinstance(value, str) or not value or value.startswith('/') or chr(92) in value or chr(0) in value:
        return False
    try:
        return (len(value.encode('utf-8')) <= 2048
                and all(part not in ('', '.', '..') for part in value.split('/')))
    except UnicodeEncodeError:
        return False


def _update_nfo_rating(service, job, index, rating):
    """Update only the committed NFO role and verify its indexed readback."""
    config = service.config.read()
    reference, output_dir = deletion_target(job, index, config)
    _item, verified_root, record = archive_item(job, index, config)
    if output_dir != verified_root:
        raise ValueError('archive output root changed during NFO update')
    records = record.get('files') if isinstance(record, dict) else None
    nfo_records = [entry for entry in records if isinstance(entry, dict) and entry.get('role') == 'nfo'] if isinstance(records, list) else []
    expected_paths: list[str] = []
    for entry in nfo_records:
        path, size, digest = entry.get('relative_path'), entry.get('size'), entry.get('sha256')
        if (not isinstance(path, str) or not _safe_relative_path(path)
                or type(size) is not int or size < 0
                or not isinstance(digest, str) or not re.fullmatch(r'[0-9a-f]{64}', digest)):
            raise ValueError('committed NFO record is invalid')
        expected_paths.append(path)
    if not expected_paths or len(set(expected_paths)) != len(expected_paths):
        raise ValueError('archive has no unique committed NFO role')
    update = getattr(service.engine, 'update_archive_text', None)
    if not callable(update):
        raise UnavailableError('归档引擎未提供安全的 NFO 更新接口')

    # Emby may legitimately add movie metadata after publication. The engine
    # binds current bytes to the owned generated NFO before calling transform;
    # historical digests must not be used to identify those current bytes.
    transformed: list[tuple[int, str]] = []

    def transform(data):
        if type(data) is not bytes:
            raise ValueError('NFO content must be bytes')
        result = set_direct_rating(data, rating)
        transformed.append((len(result), hashlib.sha256(result).hexdigest()))
        return result

    committed = update(output_dir, reference, index, role='nfo', transform=transform,
                       allow_modified=True)
    if not isinstance(committed, dict) or type(committed.get('updated')) is not bool:
        raise ValueError('NFO 文件没有提交状态')
    updated_files = committed.get('files')
    if not isinstance(updated_files, list) or len(updated_files) != len(expected_paths):
        raise ValueError('NFO 索引读回数量不一致')
    if len(transformed) != len(expected_paths):
        raise ValueError('NFO 转换数量与提交索引不一致')
    for entry, path, expected in zip(updated_files, expected_paths, transformed):
        if not isinstance(entry, dict):
            raise ValueError('NFO 索引读回格式无效')
        size, digest = entry.get('size'), entry.get('sha256')
        if (entry.get('relative_path') != path
                or type(size) is not int or size <= 0
                or not isinstance(digest, str) or not re.fullmatch(r'[0-9a-f]{64}', digest)
                or expected != (size, digest)):
            raise ValueError('NFO 索引持久化读回不一致')
    return committed


@contextmanager
def _reaction_refresh_lock(service, job, index):
    """Serialize the complete local commit across services, threads and processes.

    This is deliberately NOT archive.lock: engine reads/updates acquire that
    lock themselves. Telegram transport calls have already finished here.
    """
    _item, output_dir, _record = archive_item(job, index, service.config.read())
    with ExitStack() as stack:
        try:
            fs = stack.enter_context(SecureFS(output_dir, create=False))
            stack.enter_context(fs.lock('.organizer/reaction-refresh.lock'))
        except Exception as exc:
            raise UnavailableError('无法安全锁定归档反应刷新；SQLite 和 NFO 尚未更新，可安全重试') from exc
        yield fs


def _locked_archive_record(service, job, index, fs):
    """Revalidate the current persisted target and the locked real root inode."""
    _item, output_dir, record = archive_item(job, index, service.config.read())
    if str(output_dir) != fs.root:
        raise ConflictError('等待刷新期间归档输出根目录已变化，未继续更新')
    # Descriptor-relative no-follow verification also rejects a root replaced
    # at the same pathname while this request was waiting for the lock.
    try:
        fs.directory_signature()
    except Exception as exc:
        raise ConflictError('等待刷新期间归档输出根目录已被替换，未继续更新') from exc
    return record


def _verify_nfo_readback(service, job, index, fs, committed):
    """Confirm current index AND actual NFO bytes before releasing the lock."""
    record = _locked_archive_record(service, job, index, fs)
    files = record.get('files') if isinstance(record, dict) else None
    nfos = [entry for entry in files if isinstance(entry, dict) and entry.get('role') == 'nfo'] if isinstance(files, list) else []
    expected = committed['files']
    if len(nfos) != len(expected):
        raise ConflictError('NFO 提交后的索引文件集合已变化')
    for entry, saved in zip(nfos, expected):
        path = entry.get('relative_path')
        if (path != saved['relative_path'] or entry.get('size') != saved['size']
                or entry.get('sha256') != saved['sha256']):
            raise ConflictError('NFO 提交后已被其它写入覆盖')
        data, _parent, _file = fs.read_bytes_checked(path, MAX_NFO_BYTES)
        if len(data) != saved['size'] or hashlib.sha256(data).hexdigest() != saved['sha256']:
            raise ConflictError('NFO 提交后的实际内容读回不一致')


def persist_reactions(service, job_id, index, value, expected_source=None, *, plugin_version=None):
    """Persist only this selected work under its server-owned output-root lock."""
    (job, _source, chat_id, message_id, *_rest) = _validate_reaction_snapshot(
        service, job_id, index, value, expected_source)
    if plugin_version is None:
        plugin_version = service.latest_archive_rule(job_id)
    with _reaction_refresh_lock(service, job, index) as fs:
        return _persist_reactions_locked(service, job_id, index, value,
                                         (chat_id, message_id), fs, plugin_version)


def _persist_reactions_locked(service, job_id, index, value, expected_source, fs, plugin_version):
    # Fetch again AFTER waiting: neither a previously checked source nor a
    # previously selected root is authority to write a different current job.
    (job, source, chat_id, message_id, counts, checked_at, chat_title,
     source_url) = _validate_reaction_snapshot(service, job_id, index, value, expected_source)
    _locked_archive_record(service, job, index, fs)
    service.ensure_archive_rule(job_id, index, plugin_version)
    (job, source, chat_id, message_id, counts, checked_at, chat_title,
     source_url) = _validate_reaction_snapshot(service, job_id, index, value, expected_source)
    _locked_archive_record(service, job, index, fs)
    updates = {'reaction_counts': counts, 'reaction_counts_checked_at': checked_at,
               'chat_title': chat_title}
    if value.get('chat_type') in ('channel', 'group', 'private', 'bot'):
        updates['chat_type'] = value['chat_type']
    if source_url:
        updates['source_url'] = source_url
    try:
        service.jobs.update_archive_reactions(
            job_id, index, expected_chat_id=chat_id, expected_message_id=message_id,
            source_updates=updates)
        saved = service.jobs.get(job_id)
    except (ConflictError, NotFoundError, ValidationError, UnavailableError):
        raise
    except Exception as exc:
        raise UnavailableError(
            '反应快照 SQLite 写入或读回未能确认；NFO 尚未更新，可安全重试') from exc
    stored_result = saved.get('result') or {}
    stored_source = stored_result.get('source') if isinstance(stored_result, dict) else None
    if (not isinstance(stored_source, dict)
            or stored_source.get('reaction_counts') != counts
            or stored_source.get('reaction_counts_checked_at') != checked_at
            or type(stored_source.get('chat_id')) not in (int, str)
            or type(stored_source.get('message_id')) not in (int, str)
            or str(stored_source.get('chat_id')) != str(chat_id)
            or str(stored_source.get('message_id')) != str(message_id)):
        raise UnavailableError('反应快照 SQLite 读回不一致；NFO 尚未更新，可安全重试')
    total = sum(entry['count'] for entry in counts)
    rating = str(total // 10) + '.' + str(total % 10)
    try:
        _locked_archive_record(service, saved, index, fs)
        committed = _update_nfo_rating(service, saved, index, rating)
        latest = service._sync_archive_job(service.jobs.get(job_id))
        latest_result = latest.get('result') or {}
        latest_source = latest_result.get('source') if isinstance(latest_result, dict) else None
        if latest_source != stored_source:
            raise ConflictError('NFO 提交期间反应快照已被其它写入覆盖，请重试')
        _verify_nfo_readback(service, latest, index, fs, committed)
    except Exception as exc:
        error = UnavailableError('反应快照已保存，但 NFO rating 写入或索引持久化读回未完成；可安全重试')
        setattr(error, 'reaction_snapshot_saved', True)
        raise error from exc
    return {'job_id': job_id, 'index': index,
            'source_chat_title': stored_source.get('chat_title') or str(chat_id),
            'source_chat_id': chat_id, 'source_message_id': message_id,
            'source_message_url': _source_message_link(stored_source),
            'reaction_counts': stored_source.get('reaction_counts'),
            'reaction_counts_checked_at': stored_source.get('reaction_counts_checked_at'),
            'nfo_rating': rating}
