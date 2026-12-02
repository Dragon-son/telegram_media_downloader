"""Archive identity and image reads under a server-selected explicit output root."""
import hashlib
import json
import os
import stat
from pathlib import Path

from .errors import NotFoundError

_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK


def under(root, path, relative_to=None):
    root = Path(os.path.abspath(str(root)))
    path = Path(path)
    if not path.is_absolute():
        path = (Path(relative_to) if relative_to else root) / path
    if '..' in path.parts:
        raise ValueError('path traversal')
    path = Path(os.path.abspath(str(path)))
    path.relative_to(root)
    return path


def read_managed(root, path, limit):
    path = under(root, path)
    fd = os.open('/', _DIR_FLAGS)
    try:
        # Check every parent with O_NOFOLLOW, including the root itself. No resolve/check/open race.
        for part in path.parts[1:-1]:
            child = os.open(part, _DIR_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = child
        source = os.open(path.name, _FILE_FLAGS, dir_fd=fd)
        try:
            info = os.fstat(source)
            if not stat.S_ISREG(info.st_mode) or info.st_size <= 0 or info.st_size > limit:
                raise ValueError('not a bounded regular file')
            pieces, length = [], 0
            while True:
                chunk = os.read(source, min(65536, limit + 1 - length))
                if not chunk:
                    break
                length += len(chunk)
                if length > limit:
                    raise ValueError('oversized file')
                pieces.append(chunk)
            return b''.join(pieces)
        finally:
            os.close(source)
    finally:
        os.close(fd)


def _root(job, config):
    snapshot, payload = job.get('snapshot') or {}, job.get('payload') or {}
    if not isinstance(payload, dict):
        payload = {}
    channel = payload.get('channel') or snapshot.get('channel') or {}
    if not isinstance(channel, dict):
        channel = {}
    output = snapshot.get('output_dir') or channel.get('output_dir') or payload.get('output_dir') or config.get('save_path')
    if not output:
        raise ValueError('missing explicit output root')
    return Path(os.path.abspath(str(output)))


def _indexed_record(root, directory, item, result):
    """Honor the real engine's committed index AND per-item ownership marker."""
    try:
        marker = json.loads(read_managed(root, directory / '.organizer-item.json', 16384))
        index = json.loads(read_managed(root, root / '.organizer/index.json', 16 * 1024 * 1024))
        if not isinstance(marker, dict) or not isinstance(index, dict) or index.get('schema') != 1:
            return None
        source_key = marker.get('source_key')
        if not isinstance(source_key, str) or len(source_key) != 64 or any(c not in '0123456789abcdef' for c in source_key):
            return None
        source = result.get('source')
        plugin_id = result.get('plugin_id')
        if isinstance(source, dict) and isinstance(plugin_id, str):
            chat_id = source.get('chat_id')
            group_id, message_id = source.get('media_group_id'), source.get('message_id')
            if type(chat_id) not in (int, str) or not str(chat_id):
                return None
            if group_id not in (None, ''):
                identity = [plugin_id, str(chat_id), 'group', str(group_id)]
            elif type(message_id) in (int, str) and str(message_id):
                identity = [plugin_id, str(chat_id), 'message', str(message_id)]
            else:
                return None
            expected_key = hashlib.sha256(
                json.dumps(identity, ensure_ascii=False, separators=(',', ':')).encode('utf-8')).hexdigest()
            if expected_key != source_key:
                return None
        else:
            return None
        committed = index.get('archives', {}).get(source_key)
        if (not isinstance(committed, dict) or not marker.get('transaction')
                or committed.get('_txn') != marker['transaction']):
            return None
        for field in ('plugin_id', 'plugin_version'):
            if field in result and committed.get(field) != result[field]:
                return None
        marker_key = marker.get('key')
        if not isinstance(marker_key, str) or (item.get('key') is not None and marker_key != str(item['key'])):
            return None
        for record in committed.get('items', []):
            if not isinstance(record, dict) or record.get('key') != marker_key:
                continue
            if under(root, record.get('directory', '')) != directory:
                continue
            # The stable engine key plus its transaction-bound ownership marker
            # is authoritative; mutable title/card metadata is deliberately not.
            return record
    except (ValueError, TypeError, OSError, KeyError, AttributeError, UnicodeError):
        return None
    return None


def _indexed_poster(root, directory, item, record):
    """Validate the poster against its committed record and explicit role."""
    try:
        if not isinstance(item.get('poster'), str):
            return None
        expected = under(root, item['poster'], directory)
        poster = under(root, record.get('poster', ''), directory)
        if expected != poster or not poster.is_relative_to(directory):
            return None
        for file in record.get('files', []):
            if (isinstance(file, dict) and file.get('role') == 'poster'
                    and under(root, file.get('path', '')) == poster
                    and type(file.get('size')) is int and file['size'] > 0):
                return poster
    except (ValueError, TypeError, OSError, KeyError, AttributeError, UnicodeError):
        pass
    return None


def archive_item(job, index, config):
    """Resolve a visible archive item without requiring an image/poster asset."""
    result = job.get('result') or {}
    if not isinstance(result, dict):
        raise NotFoundError('归档 manifest 格式无效')
    items = result.get('items') or []
    if (not isinstance(items, list) or job['status'] != 'completed'
            or type(index) is not int or not 0 <= index < len(items)):
        raise NotFoundError('归档不存在')
    item = items[index]
    if isinstance(item, dict) and item.get('archive_deleted'):
        raise NotFoundError('归档作品已删除（保留任务审计）')
    try:
        if not isinstance(item, dict) or not isinstance(item.get('directory'), str):
            raise ValueError('invalid archive item')
        root = _root(job, config)
        directory = under(root, item['directory'])
        record = _indexed_record(root, directory, item, result)
        if record is not None:
            return item, root, record
        # A real engine archive must NEVER fall through to an older sidecar:
        # removed/replaced index records are authoritative, including old jobs.
        if 'relative_directory' in item and 'files' in item:
            raise ValueError('engine archive is not in the committed index')
        # Pre-index compatibility records can only establish ownership through
        # the old manifest+poster declaration. A posterless legacy row is kept
        # fail-closed; new posterless packages are proven by the engine index.
        if not isinstance(item.get('poster'), str):
            raise ValueError('legacy archive lacks its ownership manifest')
        candidates = []
        for value in (item.get('manifest'), result.get('manifest')):
            if isinstance(value, str):
                candidates.append(under(root, value, directory))
        candidates.extend([directory / 'manifest.json', directory / '.organizer-manifest.json', directory / '.organizer.json'])
        matched = None
        for candidate in candidates:
            try:
                manifest = json.loads(read_managed(root, candidate, 2 * 1024 * 1024))
            except (ValueError, OSError, UnicodeError):
                continue
            if not isinstance(manifest, dict):
                continue
            records = manifest.get('items')
            if not isinstance(records, list):
                records = [manifest.get('item') or manifest]
            for legacy in records:
                if not isinstance(legacy, dict):
                    continue
                claimed = legacy.get('directory')
                if claimed is not None and under(root, claimed) != directory:
                    continue
                if legacy.get('title') != item.get('title'):
                    continue
                poster = legacy.get('poster')
                if isinstance(poster, str):
                    expected = under(root, item['poster'], directory)
                    actual = under(root, poster, directory)
                    if actual == expected and actual.is_relative_to(directory):
                        matched = {'poster': str(actual), 'legacy_manifest': True}
                        break
            if matched:
                break
        if matched is None:
            raise ValueError('manifest does not authorize archive item')
        return item, root, matched
    except (KeyError, TypeError, ValueError, OSError) as exc:
        raise NotFoundError('未找到有效的归档 manifest') from exc


def manifest_item(job, index, config):
    """Resolve a poster under the same committed ownership checks as archives."""
    item, root, record = archive_item(job, index, config)
    poster = _indexed_poster(root, under(root, item['directory']), item, record)
    if poster is None and isinstance(record, dict) and record.get('legacy_manifest') is True:
        try:
            poster = under(root, record.get('poster', ''))
        except (TypeError, ValueError):
            poster = None
    if poster is None:
        raise NotFoundError('归档没有已验证的海报')
    return item, root, poster


def archive_deletion_revision(archive_id, root, directory):
    """Stable UI revision bound to the managed folder inode, not card metadata."""
    root = Path(os.path.abspath(str(root)))
    path = under(root, directory)
    fd = os.open('/', _DIR_FLAGS)
    try:
        for part in path.parts[1:]:
            child = os.open(part, _DIR_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = child
        info = os.fstat(fd)
        if not stat.S_ISDIR(info.st_mode):
            raise ValueError('archive target is not a directory')
        payload = json.dumps([archive_id, info.st_dev, info.st_ino],
                             ensure_ascii=False, separators=(',', ':')).encode('utf-8')
        return hashlib.sha256(payload).hexdigest()
    finally:
        os.close(fd)


def deletion_target(job, index, config):
    """Resolve only persisted job identity; never accept a client-supplied path."""
    result = job.get('result')
    items = result.get('items') if isinstance(result, dict) else None
    if (job.get('status') != 'completed' or not isinstance(items, list) or
            type(index) is not int or not 0 <= index < len(items)):
        raise NotFoundError('归档作品不存在')
    item = items[index]
    try:
        root = _root(job, config)
        if (not isinstance(item, dict) or not isinstance(item.get('relative_directory'), str) or
                'files' not in item or not result.get('plugin_id') or not isinstance(result.get('source'), dict)):
            raise ValueError('兼容 manifest 缺少真实引擎身份/完整性清单，不能安全删除')
        if under(root, item['directory']) != under(root, item['relative_directory']):
            raise ValueError('归档绝对路径与索引相对路径不一致')
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError('无法安全删除：' + str(exc)) from exc
    return result, root


def deletion_status(engine, job, index, config) -> dict:
    try:
        result, root = deletion_target(job, index, config)
        callback = getattr(engine, 'archive_deletion_status', None)
        if not callable(callback):
            raise ValueError('当前引擎未提供可恢复作品删除能力')
        status = callback(root, result, index)
        if not isinstance(status, dict):
            raise ValueError('当前引擎返回了无效删除状态')
        return status
    except (ValueError, NotFoundError) as exc:
        return {'present': True, 'deletable': False, 'deletion_revision': None,
                'deletion_reason': str(exc)}


def poster_bytes(job, index, config):
    _, root, poster = manifest_item(job, index, config)
    extension = poster.suffix.lower()
    if extension not in ('.jpg', '.jpeg', '.png', '.webp', '.gif'):
        raise NotFoundError('归档海报格式不受支持')
    try:
        data = read_managed(root, poster, 20 * 1024 * 1024)
    except (OSError, ValueError) as exc:
        raise NotFoundError('归档海报不可用') from exc
    if data.startswith(b'\xff\xd8\xff') and extension in ('.jpg', '.jpeg'):
        mimetype = 'image/jpeg'
    elif data.startswith(b'\x89PNG\r\n\x1a\n') and extension == '.png':
        mimetype = 'image/png'
    elif data.startswith((b'GIF87a', b'GIF89a')) and extension == '.gif':
        mimetype = 'image/gif'
    elif data.startswith(b'RIFF') and data[8:12] == b'WEBP' and extension == '.webp':
        mimetype = 'image/webp'
    else:
        raise NotFoundError('归档海报内容不是已验证图片')
    return data, mimetype
