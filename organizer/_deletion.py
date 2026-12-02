"""Folder-scoped item deletion. Call only while holding archive.lock.

The index is the commit point. Before commit a quarantined directory is restored;
after commit the journal's owned directory is safely purged, with restartable GC.
File contents are not part of deletion authorization. Deletion never changes the
archive publication transaction (siblings own it).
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


def _source_identity(source):
    """Return immutable Telegram source identity, excluding mutable message metadata."""
    if not isinstance(source, dict):
        return None
    chat_id = source.get('chat_id')
    if type(chat_id) not in (int, str) or not str(chat_id):
        return None
    group_id = source.get('media_group_id')
    if group_id is not None and str(group_id):
        return ('group', str(chat_id), str(group_id))
    message_id = source.get('message_id')
    if type(message_id) not in (int, str) or not str(message_id):
        return None
    return ('message', str(chat_id), str(message_id))


def _select(fs, index, source_key, reference, item):
    manifest = index['archives'].get(source_key)
    if not isinstance(manifest, dict):
        return None, None
    if (manifest.get('plugin_id') != reference.get('plugin_id') or
            manifest.get('plugin_version') != reference.get('plugin_version') or
            _source_identity(manifest.get('source')) != _source_identity(reference.get('source'))):
        raise OrganizerError('Archive source/version changed; refresh the archive list')
    matches = [record for record in manifest['items'] if record.get('key') == item.get('key')]
    if not matches:
        return manifest, None
    # Item display metadata and declared sidecars are not deletion identity.
    # The committed source/version, stable key, directory and folder revision
    # authorize the exact target; never compare a mutable card payload here.
    if len(matches) != 1 or any(matches[0].get(field) != item.get(field)
                                for field in ('directory', 'relative_directory')):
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
    # not inspect or hash its child files: packages may create or rewrite sidecars.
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
