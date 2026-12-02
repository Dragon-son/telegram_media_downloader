"""Fail-closed item deletion. Call only while holding archive.lock.

The index is the commit point. Before commit a quarantined directory is restored;
after commit only the journal's verified files are unlinked, with restartable GC.
Deletion never changes the archive publication transaction (siblings own it).
"""
import copy
import hashlib
import json
import os
import re
import stat
import uuid

from ._filesystem import DIR_FLAGS, FILE_FLAGS, MAX_MANAGED_JSON_BYTES, validate_relative
from .errors import OrganizerError

INDEX = '.organizer/index.json'
JOURNALS = '.organizer/deletions'
QUARANTINE = '.organizer/deleted'
MARKER = '.organizer-item.json'


def digest_file(fs, relative):
    with fs.parent(relative) as (parent, name):
        fd = os.open(name, FILE_FLAGS, dir_fd=parent)
    try:
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode):
            raise OrganizerError('Archive file is not regular')
        digest = hashlib.sha256()
        while True:
            block = os.read(fd, 1024 * 1024)
            if not block:
                break
            digest.update(block)
        after = os.fstat(fd)
        if signature(before) != signature(after):
            raise OrganizerError('Archive file changed during verification')
        return digest.hexdigest()
    finally:
        os.close(fd)


def signature(info):
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns]


def token(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
                                    separators=(',', ':'), allow_nan=False).encode()).hexdigest()


def _hex(value, length):
    return isinstance(value, str) and re.fullmatch('[0-9a-f]{' + str(length) + '}', value)


def _paths(item):
    directory = validate_relative(item['relative_directory'])
    files = {}
    directories = {''}
    if not isinstance(item.get('files'), list) or not item['files']:
        raise OrganizerError('Archive has no verifiable file inventory')
    for record in item['files']:
        relative = validate_relative(record['relative_path'])
        if not relative.startswith(directory + '/'):
            raise OrganizerError('Archive file escapes item directory')
        name = validate_relative(relative[len(directory) + 1:])
        if name in files or not _hex(record.get('sha256'), 64):
            raise OrganizerError('归档缺少完整性摘要或清单冲突；请重新整理后再删除')
        if type(record.get('size')) is not int or record['size'] < 0:
            raise OrganizerError('Invalid archive file size')
        files[name] = record
        parent = name.rpartition('/')[0]
        while parent:
            directories.add(parent)
            parent = parent.rpartition('/')[0]
    if set(files) & directories:
        raise OrganizerError('Archive file/directory conflict')
    return directory, files, directories


def _inventory(fs, location, item, source_key, transaction, *, expected=None, partial=False,
               hash_contents=True):
    """Enumerate exact declared tree, rejecting extras, links and byte changes.

    Listing computes an optimistic stat-based revision instead of hashing every
    movie on every eight-second UI poll. The destructive operation always hashes
    every byte before commit; the revision binds path, inode, size and mtime.
    """
    _, files, dirs = _paths(item)
    allowed_files = set(files) | {MARKER}
    allowed_dirs = dirs
    found = {}
    if expected is not None:
        if (not isinstance(expected, dict) or set(expected) != allowed_files | allowed_dirs or
                any(not isinstance(v, dict) for v in expected.values())):
            raise OrganizerError('Invalid deletion inventory')

    def visit(fd, prefix):
        info = os.fstat(fd)
        path = prefix
        found[path] = {'kind': 'dir', 'identity': [info.st_dev, info.st_ino]}
        if expected is not None and found[path] != expected[path]:
            raise OrganizerError('Archive directory changed during deletion')
        for name in sorted(os.listdir(fd)):
            path = prefix + '/' + name if prefix else name
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if path in allowed_dirs and stat.S_ISDIR(info.st_mode):
                child = os.open(name, DIR_FLAGS, dir_fd=fd)
                try:
                    visit(child, path)
                finally:
                    os.close(child)
            elif path in allowed_files and stat.S_ISREG(info.st_mode):
                child = os.open(name, FILE_FLAGS, dir_fd=fd)
                try:
                    before = os.fstat(child)
                    if signature(before) != signature(info):
                        raise OrganizerError('Archive file was replaced')
                    digest = hashlib.sha256()
                    chunks = []
                    length = 0
                    # Hash small metadata/image files on list refresh, but do not
                    # stream large media until a delete is explicitly confirmed.
                    verify_content = hash_contents or before.st_size <= 1024 * 1024
                    if path == MARKER or verify_content:
                        while True:
                            data = os.read(child, 1024 * 1024)
                            if not data:
                                break
                            digest.update(data)
                            if path == MARKER:
                                length += len(data)
                                if length > 16384:
                                    raise OrganizerError('Oversized ownership marker')
                                chunks.append(data)
                    if signature(before) != signature(os.fstat(child)):
                        raise OrganizerError('Archive file changed during deletion')
                finally:
                    os.close(child)
                sha = digest.hexdigest() if path == MARKER or verify_content else None
                if path == MARKER:
                    marker = json.loads(b''.join(chunks))
                    if marker != {'source_key': source_key, 'transaction': transaction, 'key': item['key']}:
                        raise OrganizerError('Archive ownership marker mismatch')
                elif before.st_size != files[path]['size']:
                    raise OrganizerError('Archive file size changed; refusing deletion')
                elif verify_content and sha != files[path]['sha256']:
                    raise OrganizerError('Archive file contents changed; refusing deletion')
                found[path] = {'kind': 'file', 'identity': signature(before)}
                if sha is not None:
                    found[path]['sha256'] = sha
                if expected is not None and found[path] != expected[path]:
                    raise OrganizerError('Archive file identity changed during deletion')
            else:
                raise OrganizerError('Archive contains unknown files, symlinks or unsafe entries')
    fd = fs.open_dir(location)
    try:
        visit(fd, '')
    finally:
        os.close(fd)
    if not partial and set(found) != allowed_files | allowed_dirs:
        raise OrganizerError('Archive inventory is incomplete')
    return found


def _select(fs, index, source_key, reference, item):
    manifest = index['archives'].get(source_key)
    if not isinstance(manifest, dict):
        return None, None
    for field in ('plugin_id', 'plugin_version', 'source'):
        if manifest.get(field) != reference.get(field):
            raise OrganizerError('Archive source/version changed; refresh the archive list')
    matches = [record for record in manifest['items'] if record.get('key') == item.get('key')]
    if not matches:
        return manifest, None
    if len(matches) != 1 or matches[0] != {k: v for k, v in item.items()
                                         if k not in ('archive_deleted', 'deletion_revision')}:
        raise OrganizerError('Archive item changed; refresh the archive list')
    record = matches[0]
    directory = validate_relative(record['relative_directory'])
    if (record.get('directory') != os.path.join(fs.root, directory) or
            not _hex(manifest.get('_txn'), 32)):
        raise OrganizerError('Invalid or inconsistent archive paths/publication identity')
    for owner, other in index['archives'].items():
        for candidate in other['items']:
            if candidate is record:
                continue
            path = validate_relative(candidate['relative_directory'])
            if path == directory or path.startswith(directory + '/') or directory.startswith(path + '/'):
                raise OrganizerError('Conflicting archive ownership')
    return manifest, record


def _directory_identity(fs, relative):
    """Return the target directory's identity without following any link."""
    relative = validate_relative(relative, internal=True)
    fd = fs.open_dir(relative)
    try:
        info = os.fstat(fd)
        if not stat.S_ISDIR(info.st_mode):
            raise OrganizerError('Archive work path is not a directory')
        return [info.st_dev, info.st_ino]
    finally:
        os.close(fd)


def _journal_directory_identity(journal):
    identity = journal.get('directory_identity')
    if identity is None:
        # Read deletion journals written by the previous, file-inventory format.
        identity = journal.get('inventory', {}).get('', {}).get('identity')
    if (not isinstance(identity, list) or len(identity) != 2 or
            any(type(value) is not int or value < 0 for value in identity)):
        raise OrganizerError('Invalid deletion directory identity')
    return identity


def revision_token(source_key, manifest, item, directory_identity):
    # Bind the selected archive record and folder identity, but deliberately do
    # not inspect or hash its child files: Emby may create or rewrite sidecars.
    return token([source_key, manifest, item['key'], directory_identity])


def inspect(fs, index, source_key, reference, item):
    manifest, record = _select(fs, index, source_key, reference, item)
    if record is None:
        receipt = (manifest or {}).get('_deleted', {}).get(item.get('key'), {})
        # Only a complete durable tombstone authorizes repairing historical job
        # audit rows; an absent/replaced item alone is not deletion evidence.
        proven = (isinstance(receipt, dict) and
                  set(receipt) == {'transaction', 'revision', 'journal_digest'} and
                  _hex(receipt.get('transaction'), 32) and _hex(receipt.get('revision'), 64) and
                  _hex(receipt.get('journal_digest'), 64))
        return {'present': False, 'deletable': False,
                'deletion_revision': receipt['revision'] if proven else None,
                'deletion_reason': '作品已删除或已被新归档替换'}
    identity = _directory_identity(fs, record['relative_directory'])
    return {'present': True, 'deletable': True,
            'deletion_revision': revision_token(source_key, manifest, record, identity),
            'deletion_reason': None}


def _purge(fs, location, journal):
    """Remove the selected work folder without following links or crossing mounts."""
    identity = _journal_directory_identity(journal)
    fd = fs.open_dir(location)
    try:
        root = os.fstat(fd)
        if [root.st_dev, root.st_ino] != identity:
            raise OrganizerError('Archive work folder was replaced during cleanup')

        def empty(directory_fd):
            for name in sorted(os.listdir(directory_fd)):
                info = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
                if stat.S_ISDIR(info.st_mode):
                    if info.st_dev != root.st_dev:
                        raise OrganizerError('Refusing to cross a mounted filesystem inside archive')
                    child = os.open(name, DIR_FLAGS, dir_fd=directory_fd)
                    try:
                        opened = os.fstat(child)
                        if (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino):
                            raise OrganizerError('Archive subdirectory changed during cleanup')
                        empty(child)
                    finally:
                        os.close(child)
                    current = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
                    if (not stat.S_ISDIR(current.st_mode) or
                            (current.st_dev, current.st_ino) != (info.st_dev, info.st_ino)):
                        raise OrganizerError('Archive subdirectory replaced during cleanup')
                    os.rmdir(name, dir_fd=directory_fd)
                else:
                    # unlink removes symlinks and special files as entries; it
                    # never follows a symlink to a path outside the archive.
                    os.unlink(name, dir_fd=directory_fd)
            os.fsync(directory_fd)

        empty(fd)
    finally:
        os.close(fd)
    with fs.parent(location) as (parent, name):
        current = os.stat(name, dir_fd=parent, follow_symlinks=False)
        if (not stat.S_ISDIR(current.st_mode) or
                [current.st_dev, current.st_ino] != identity):
            raise OrganizerError('Archive work folder was replaced during cleanup')
        os.rmdir(name, dir_fd=parent)
        os.fsync(parent)


def _discard_unpublished_writes(fs, directory):
    """Clean SecureFS's reserved, unpublished names, never a journal or tree.

    A crash can leave empty/truncated JSON before replace, so contents are not
    authority. Require the exact private name, owner, mode and single-link inode
    created by SecureFS; reject suspicious entries instead of following/removing
    them. The archive lock excludes concurrent legitimate managed writes.
    """
    for name in fs.list_names(directory):
        if not name.startswith('.write-'):
            continue
        if not re.fullmatch(r'\.write-[0-9a-f]{32}', name):
            raise OrganizerError('Unexpected managed write temporary')
        with fs.parent(directory + '/' + name) as (parent, basename):
            before = os.stat(basename, dir_fd=parent, follow_symlinks=False)
            if (not stat.S_ISREG(before.st_mode) or stat.S_IMODE(before.st_mode) != 0o600 or
                    before.st_uid != os.geteuid() or before.st_nlink != 1 or
                    before.st_size > MAX_MANAGED_JSON_BYTES):
                raise OrganizerError('Unsafe managed write temporary')
            fd = os.open(basename, FILE_FLAGS, dir_fd=parent)
            try:
                opened = os.fstat(fd)
                current = os.stat(basename, dir_fd=parent, follow_symlinks=False)
                if any(signature(info) != signature(before) or info.st_ctime_ns != before.st_ctime_ns
                       for info in (opened, current)):
                    raise OrganizerError('Managed write temporary was replaced')
                os.unlink(basename, dir_fd=parent)
                os.fsync(parent)
            finally:
                os.close(fd)


def recover(fs, index):
    fs.mkdir(JOURNALS)
    fs.mkdir(QUARANTINE)
    # The caller already read the authoritative index, not its unpublished
    # temporary. Clean both journal-write and index-write crash leftovers.
    _discard_unpublished_writes(fs, '.organizer')
    _discard_unpublished_writes(fs, JOURNALS)
    for name in fs.list_names(JOURNALS):
        if not re.fullmatch(r'[0-9a-f]{32}\.json', name):
            raise OrganizerError('Unexpected deletion journal')
        path = JOURNALS + '/' + name
        journal = fs.read_json(path)
        tx = name[:-5]
        if (not isinstance(journal, dict) or journal.get('transaction') != tx or
                not _hex(journal.get('source_key'), 64) or not _hex(journal.get('publication'), 32) or
                not _hex(journal.get('revision'), 64)):
            raise OrganizerError('Invalid deletion journal')
        item = journal['item']
        target = validate_relative(item['relative_directory'])
        identity = _journal_directory_identity(journal)
        location = QUARANTINE + '/' + tx
        manifest = index['archives'].get(journal['source_key'], {})
        receipt = manifest.get('_deleted', {}).get(item['key'])
        committed = receipt == {'transaction': tx, 'revision': journal['revision'],
                                'journal_digest': token(journal)}
        if committed:
            if any(i['key'] == item['key'] for i in manifest['items']):
                raise OrganizerError('Deleted item still present in archive index')
            if fs.exists(location):
                _purge(fs, location, journal)
        else:
            if manifest.get('_txn') != journal['publication'] or item not in manifest.get('items', []):
                raise OrganizerError('Deletion recovery conflicts with archive index')
            if fs.exists(location):
                if _directory_identity(fs, location) != identity:
                    raise OrganizerError('Deletion quarantine folder was replaced')
                if fs.exists(target):
                    raise OrganizerError('Deletion rollback target unexpectedly exists')
                fs.rename(location, target)
            else:
                if _directory_identity(fs, target) != identity:
                    raise OrganizerError('Deletion rollback folder was replaced')
        fs.unlink(path)
    # A quarantine without a journal cannot be proven safe to remove.
    if fs.list_names(QUARANTINE):
        raise OrganizerError('Unjournaled deletion quarantine; manual review required')


def delete(fs, index, source_key, reference, item, expected_revision):
    if not _hex(expected_revision, 64):
        raise OrganizerError('A valid expected_revision is required')
    manifest, record = _select(fs, index, source_key, reference, item)
    if record is None:
        receipt = (manifest or {}).get('_deleted', {}).get(item.get('key'), {})
        if receipt.get('revision') == expected_revision:
            return {'deleted': True, 'already_deleted': True}
        raise OrganizerError('Archive no longer exists or revision changed; refresh the archive list')
    identity = _directory_identity(fs, record['relative_directory'])
    if revision_token(source_key, manifest, record, identity) != expected_revision:
        raise OrganizerError('Archive revision changed; refresh the archive list')
    tx = uuid.uuid4().hex
    journal = {'transaction': tx, 'source_key': source_key, 'publication': manifest['_txn'],
               'revision': expected_revision, 'item': record, 'directory_identity': identity}
    journal_path = JOURNALS + '/' + tx + '.json'
    location = QUARANTINE + '/' + tx
    # No public change before this journal is durable.
    fs.write_json(journal_path, journal)
    try:
        if _directory_identity(fs, record['relative_directory']) != identity:
            raise OrganizerError('Archive work folder changed before deletion')
        fs.rename(record['relative_directory'], location)
        if _directory_identity(fs, location) != identity:
            raise OrganizerError('Archive work folder changed during deletion')
        updated = copy.deepcopy(index)
        current = updated['archives'][source_key]
        current['items'] = [i for i in current['items'] if i['key'] != record['key']]
        current.setdefault('_deleted', {})[record['key']] = {
            'transaction': tx, 'revision': expected_revision, 'journal_digest': token(journal)}
        fs.write_json(INDEX, updated)
    except BaseException:
        # Includes the ambiguous replace-succeeded/fsync-failed index write.
        recover(fs, fs.read_json(INDEX, {'schema': 1, 'archives': {}}))
        raise
    recover(fs, updated)
    return {'deleted': True, 'already_deleted': False}
