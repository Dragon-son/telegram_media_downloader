"""Archive identity and image reads under a server-selected explicit output root."""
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


def _indexed_poster(root, directory, item, result):
    """Honor the real engine's committed index AND per-item ownership marker."""
    try:
        marker = json.loads(read_managed(root, directory / '.organizer-item.json', 16384))
        index = json.loads(read_managed(root, root / '.organizer/index.json', 16 * 1024 * 1024))
        if not isinstance(marker, dict) or not isinstance(index, dict) or index.get('schema') != 1:
            return None
        key = marker.get('source_key')
        if not isinstance(key, str) or len(key) != 64 or any(c not in '0123456789abcdef' for c in key):
            return None
        committed = index.get('archives', {}).get(key)
        if not isinstance(committed, dict) or not marker.get('transaction') or committed.get('_txn') != marker['transaction']:
            return None
        for field in ('plugin_id', 'plugin_version'):
            if field in result and committed.get(field) != result[field]:
                return None
        for record in committed.get('items', []):
            if not isinstance(record, dict) or record.get('key') != marker.get('key'):
                continue
            if item.get('key') is not None and record.get('key') != item['key']:
                continue
            if under(root, record.get('directory', '')) != directory or record.get('title') != item.get('title'):
                continue
            expected = under(root, item['poster'], directory)
            poster = under(root, record.get('poster', ''), directory)
            if expected != poster or not poster.is_relative_to(directory):
                continue
            # The manifest must explicitly declare this file as a media poster, not merely name a path.
            for file in record.get('files', []):
                if (isinstance(file, dict) and file.get('role') == 'poster' and
                    under(root, file.get('path', '')) == poster and
                    type(file.get('size')) is int and file['size'] > 0):
                    return poster
    except (ValueError, TypeError, OSError, KeyError, AttributeError, UnicodeError):
        return None
    return None


def manifest_item(job, index, config):
    result = job.get('result') or {}
    if not isinstance(result, dict):
        raise NotFoundError('归档 manifest 格式无效')
    items = result.get('items') or []
    if not isinstance(items, list) or job['status'] != 'completed' or not isinstance(index, int) or not 0 <= index < len(items):
        raise NotFoundError('归档不存在')
    item = items[index]
    if isinstance(item, dict) and item.get('archive_deleted'):
        raise NotFoundError('归档作品已删除（保留任务审计）')
    try:
        if not isinstance(item, dict) or not isinstance(item.get('directory'), str):
            raise ValueError('invalid archive item')
        root = _root(job, config)
        directory = under(root, item['directory'])
        indexed = _indexed_poster(root, directory, item, result)
        if indexed is not None:
            return item, root, indexed
        # A real engine archive must NEVER fall through to an older sidecar:
        # removed/replaced index records are authoritative, including old jobs.
        if 'relative_directory' in item and 'files' in item:
            raise ValueError('engine archive is not in the committed index')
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
            for record in records:
                if not isinstance(record, dict):
                    continue
                claimed = record.get('directory')
                if claimed is not None and under(root, claimed) != directory:
                    continue
                if record.get('title') != item.get('title'):
                    continue
                poster = record.get('poster')
                if isinstance(poster, str) and isinstance(item.get('poster'), str):
                    expected = under(root, item['poster'], directory)
                    actual = under(root, poster, directory)
                    if actual == expected and actual.is_relative_to(directory):
                        matched = actual
                        break
            if matched:
                break
        if matched is None:
            raise ValueError('manifest does not authorize poster')
        return item, root, matched
    except (KeyError, TypeError, ValueError, OSError) as exc:
        raise NotFoundError('未找到有效的归档 manifest') from exc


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
