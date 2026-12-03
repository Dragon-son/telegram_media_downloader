"""Real engine, synthetic bytes, temporary roots; no network or real media."""
import copy
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

from organizer import OrganizerEngine, OrganizerError
from organizer import _deletion
from organizer._filesystem import SecureFS


class DeleteFixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='organizer-delete-')
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.out = self.root / 'out'
        self.engine = OrganizerEngine(self.root / 'state')
        self.message = {'chat_id': 7, 'message_id': 42, 'media_group_id': 'group',
                        'caption': '作品\n社区作者： #作者\n正文', 'media': [
                            {'id': '1', 'type': 'video', 'file_name': 'a.mp4', 'size': 3},
                            {'id': '2', 'type': 'video', 'file_name': 'b.mov', 'size': 3},
                            {'id': '3', 'type': 'photo', 'file_name': 'p.jpg', 'size': 8}]}
        self.paths = {}
        for media in self.message['media']:
            path = self.root / media['file_name']
            path.write_bytes(b'\xff\xd8\xffphoto' if media['id'] == '3' else b'123')
            self.paths[media['id']] = str(path)
        self.result = self.engine.organize('emby', self.message, self.paths, self.out)

    def status(self, index=0):
        return self.engine.archive_deletion_status(self.out, self.result, index)

    def delete(self, index=0, revision=None):
        return self.engine.delete_archive_item(self.out, self.result, index,
                                              revision or self.status(index)['deletion_revision'])

    def archive_index(self):
        return json.loads((self.out / '.organizer/index.json').read_text())

    def manifest(self):
        return next(iter(self.archive_index()['archives'].values()))

    def recover(self):
        self.engine = OrganizerEngine(self.root / 'state')
        with SecureFS(self.out) as fs, fs.lock('.organizer/archive.lock'):
            self.engine._recover(fs, fs.read_json('.organizer/index.json'))

    def assert_clean(self):
        self.assertEqual(list((self.out / '.organizer/deletions').iterdir()), [])
        self.assertEqual(list((self.out / '.organizer/deleted').iterdir()), [])

    def assert_sources(self):
        self.assertEqual(Path(self.paths['1']).read_bytes(), b'123')
        self.assertEqual(Path(self.paths['2']).read_bytes(), b'123')
        self.assertEqual(Path(self.paths['3']).read_bytes(), b'\xff\xd8\xffphoto')


class ItemDeletionTests(DeleteFixture):
    def test_deletes_one_item_keeps_sibling_publication_and_cached_inodes(self):
        sibling = self.result['items'][1]
        old_tx = self.manifest()['_txn']
        saved = {f['path']: Path(f['path']).read_bytes() for f in sibling['files']}
        inode = Path(sibling['poster']).stat().st_ino
        outcome = self.delete()
        self.assertTrue(outcome['deleted'])
        self.assertFalse(Path(self.result['items'][0]['directory']).exists())
        self.assertEqual({p: Path(p).read_bytes() for p in saved}, saved)
        self.assertEqual(Path(sibling['poster']).stat().st_ino, inode)
        self.assertEqual(self.manifest()['_txn'], old_tx)
        marker = json.loads((Path(sibling['directory']) / '.organizer-item.json').read_text())
        self.assertEqual(marker['transaction'], old_tx)
        self.assertEqual([i['key'] for i in self.manifest()['items']], [sibling['key']])
        self.assert_sources()
        self.assert_clean()

    def test_last_item_tombstone_is_durable_idempotent_and_not_republished(self):
        self.delete()
        revision = self.status(1)['deletion_revision']
        self.delete(1, revision)
        self.recover()
        self.assertEqual(self.manifest()['items'], [])
        self.assertEqual(len(self.manifest()['_deleted']), 2)
        self.assertTrue(self.delete(1, revision)['already_deleted'])
        again = self.engine.organize('emby', self.message, {}, self.out)
        self.assertEqual(again['items'], [])
        self.assertFalse(self.status(0)['present'])
        self.assertFalse(self.status(1)['present'])
        self.assert_sources()
        self.assert_clean()

    def test_sibling_revision_becomes_stale_without_invalidating_ownership(self):
        revision = self.status(1)['deletion_revision']
        self.delete()
        with self.assertRaisesRegex(OrganizerError, 'revision changed'):
            self.delete(1, revision)
        self.assertTrue(Path(self.result['items'][1]['poster']).exists())
        self.delete(1)

    def test_refresh_changes_revision_and_cannot_resurrect_deleted_key(self):
        old_revision = self.status()['deletion_revision']
        refreshed = self.engine.organize('emby', self.message, {}, self.out)
        with self.assertRaisesRegex(OrganizerError, 'revision changed'):
            self.engine.delete_archive_item(self.out, refreshed, 0, old_revision)
        self.result = refreshed
        self.delete()
        again = self.engine.organize('emby', self.message, {}, self.out)
        self.assertEqual([i['key'] for i in again['items']], [self.result['items'][1]['key']])
        self.assertFalse(Path(self.result['items'][0]['directory']).exists())
        self.assertEqual(len(self.manifest()['_deleted']), 1)
        self.assert_sources()

    def test_reaction_snapshot_refresh_does_not_change_archive_source_identity_for_delete(self):
        revision = self.status()['deletion_revision']
        refreshed = copy.deepcopy(self.result)
        refreshed['source'].update({
            'chat_title': '来源频道',
            'source_url': 'https://t.me/source/42',
            'reaction_counts': [{'emoji': '👍', 'count': 8}],
            'reaction_counts_checked_at': '2026-12-02T05:02:00+00:00',
        })
        status = self.engine.archive_deletion_status(self.out, refreshed, 0)
        self.assertTrue(status['deletable'], status)
        self.assertEqual(status['deletion_revision'], revision)
        self.assertTrue(self.engine.delete_archive_item(self.out, refreshed, 0, revision)['deleted'])
        self.assertFalse(Path(self.result['items'][0]['directory']).exists())
        self.assert_sources()

    def test_large_media_listing_and_delete_do_not_stream_file_contents(self):
        media = self.root / 'large.mp4'
        media.write_bytes(b'v' * (2 * 1024 * 1024))
        poster = self.root / 'large-poster.jpg'
        poster.write_bytes(b'\xff\xd8\xffposter')
        message = {'chat_id': 99, 'message_id': 1, 'caption': 'Large\n社区作者： #作者',
                   'media': [{'id': 'large', 'type': 'video', 'file_name': 'large.mp4',
                              'size': media.stat().st_size},
                             {'id': 'poster', 'type': 'photo', 'file_name': 'large-poster.jpg',
                              'size': poster.stat().st_size}]}
        result = self.engine.organize('emby', message,
                                      {'large': str(media), 'poster': str(poster)}, self.root / 'large-out')
        original_read = _deletion.os.read
        def reject_large_content(fd, amount):
            if os.fstat(fd).st_size > 1024 * 1024:
                raise AssertionError('archive listing streamed a large file')
            return original_read(fd, amount)
        with mock.patch.object(_deletion.os, 'read', reject_large_content):
            status = self.engine.archive_deletion_status(self.root / 'large-out', result, 0)
            self.assertTrue(status['deletable'], status)
            outcome = self.engine.delete_archive_item(self.root / 'large-out', result, 0,
                                                      status['deletion_revision'])
        self.assertTrue(outcome['deleted'])
        self.assertFalse(Path(result['items'][0]['directory']).exists())
        self.assertEqual(media.read_bytes(), b'v' * (2 * 1024 * 1024))

    def test_changed_metadata_and_media_are_still_deleted_with_the_work_folder(self):
        revision = self.status()['deletion_revision']
        nfo = Path(self.result['items'][0]['nfo'])
        data = nfo.read_bytes()
        nfo.write_bytes(b'x' * len(data))
        Path(self.result['items'][0]['video']).write_bytes(b'changed video')
        self.assertTrue(self.status()['deletable'])
        self.assertTrue(self.delete(revision=revision)['deleted'])
        self.assertFalse(Path(self.result['items'][0]['directory']).exists())
        self.assertEqual(len(self.manifest()['items']), 1)

    def test_unknown_entries_and_missing_declared_files_are_removed_with_the_folder(self):
        directory = Path(self.result['items'][0]['directory'])
        revision = self.status()['deletion_revision']
        external = self.root / 'must-survive'
        external.write_bytes(b'external')
        extra = directory / 'unmanaged'
        extra.mkdir()
        (extra / 'metadata.nfo').write_text('Emby sidecar', encoding='utf-8')
        (directory / 'unknown.txt').write_text('unknown', encoding='utf-8')
        (directory / 'outside-link').symlink_to(external)
        os.mkfifo(directory / 'fifo')
        Path(self.result['items'][0]['nfo']).unlink()
        self.assertTrue(self.status()['deletable'])
        self.assertTrue(self.delete(revision=revision)['deleted'])
        self.assertFalse(directory.exists())
        self.assertEqual(external.read_bytes(), b'external')
        self.assert_sources()

    def test_symlinks_inside_work_folder_are_removed_as_entries_without_following(self):
        revision = self.status()['deletion_revision']
        video = Path(self.result['items'][0]['video'])
        saved = video.read_bytes()
        external = self.root / 'external-video'
        external.write_bytes(b'private external')
        video.unlink()
        video.symlink_to(external)
        self.assertTrue(self.delete(revision=revision)['deleted'])
        self.assertFalse(Path(self.result['items'][0]['directory']).exists())
        self.assertEqual(external.read_bytes(), b'private external')
        self.assertTrue(Path(self.result['items'][1]['directory']).exists())
        self.assert_sources()

    def test_item_and_parent_symlinks_are_still_not_followed(self):
        revision = self.status()['deletion_revision']
        video = Path(self.result['items'][0]['video'])
        saved = video.read_bytes()
        video.unlink()
        video.write_bytes(saved)
        directory = Path(self.result['items'][0]['directory'])
        moved = directory.with_name('held')
        directory.rename(moved)
        directory.symlink_to(moved, target_is_directory=True)
        with self.assertRaises(OrganizerError):
            self.delete(revision=revision)
        directory.unlink()
        moved.rename(directory)
        author = directory.parent
        parent_backup = author.with_name('held-parent')
        author.rename(parent_backup)
        author.symlink_to(parent_backup, target_is_directory=True)
        with self.assertRaises(OrganizerError):
            self.delete(revision=revision)
        self.assert_sources()

    def test_index_overlap_is_still_rejected_without_inspecting_work_folder_files(self):
        revision = self.status()['deletion_revision']
        index = self.archive_index()
        manifest = next(iter(index['archives'].values()))
        conflicting = copy.deepcopy(manifest['items'][0])
        conflicting['key'] = 'conflict'
        manifest['items'].append(conflicting)
        (self.out / '.organizer/index.json').write_text(json.dumps(index))
        with self.assertRaisesRegex(OrganizerError, 'Conflicting'):
            self.delete(revision=revision)
        self.assert_sources()

    def test_pre_digest_engine_archives_disable_delete_with_reason(self):
        index = self.archive_index()
        for manifest in index['archives'].values():
            for item in manifest['items']:
                for file in item['files']:
                    file.pop('sha256')
        (self.out / '.organizer/index.json').write_text(json.dumps(index))
        self.result = {k: v for k, v in next(iter(index['archives'].values())).items() if not k.startswith('_')}
        status = self.status()
        self.assertTrue(status['deletable'])
        self.assertIsNone(status['deletion_reason'])
        self.assertTrue(self.delete(revision=status['deletion_revision'])['deleted'])

    def test_unpublished_write_cleanup_rejects_unknown_or_unsafe_entries(self):
        revision = self.status()['deletion_revision']
        index_before = (self.out / '.organizer/index.json').read_bytes()
        external = self.root / 'external-private-file'
        external.write_bytes(b'never remove or follow this synthetic outside file')
        external.chmod(0o600)
        for folder in (self.out / '.organizer', self.out / '.organizer/deletions'):
            for kind in ('unknown-name', 'symlink', 'directory', 'fifo', 'hardlink', 'public-mode'):
                with self.subTest(folder=folder.name, kind=kind):
                    name = '.write-not-a-uuid' if kind == 'unknown-name' else '.write-' + 'a' * 32
                    temporary = folder / name
                    if kind == 'symlink':
                        temporary.symlink_to(external)
                    elif kind == 'directory':
                        temporary.mkdir()
                    elif kind == 'fifo':
                        os.mkfifo(temporary, 0o600)
                    elif kind == 'hardlink':
                        os.link(external, temporary)
                    else:
                        temporary.write_bytes(b'unknown bytes must survive')
                        temporary.chmod(0o644 if kind == 'public-mode' else 0o600)
                    before = temporary.lstat()
                    status = self.status()
                    self.assertFalse(status['deletable'], status)
                    self.assertIn('temporary', str(status['deletion_reason']))
                    with self.assertRaises(OrganizerError):
                        self.delete(revision=revision)
                    with self.assertRaises(OrganizerError):
                        self.engine.organize('emby', self.message, {}, self.out)
                    self.assertEqual(temporary.lstat().st_ino, before.st_ino)
                    self.assertEqual(external.read_bytes(), b'never remove or follow this synthetic outside file')
                    self.assertEqual((self.out / '.organizer/index.json').read_bytes(), index_before)
                    temporary.rmdir() if kind == 'directory' else temporary.unlink()
        self.assertTrue(self.status()['deletable'])
        self.assert_sources()

    def test_unpublished_write_cleanup_never_follows_a_linked_parent(self):
        revision = self.status()['deletion_revision']
        directory = self.out / '.organizer/deletions'
        held = self.out / '.organizer/held-deletions'
        outside = self.root / 'outside-journals'
        outside.mkdir()
        unknown = outside / ('.write-' + 'd' * 32)
        unknown.write_bytes(b'private external file')
        unknown.chmod(0o600)
        directory.rename(held)
        directory.symlink_to(outside, target_is_directory=True)
        self.assertFalse(self.status()['deletable'])
        with self.assertRaises(OrganizerError):
            self.delete(revision=revision)
        self.assertEqual(unknown.read_bytes(), b'private external file')
        self.assertTrue(directory.is_symlink())
        directory.unlink()
        held.rename(directory)
        self.assertTrue(self.status()['deletable'])

    def test_unpublished_write_replacement_is_not_unlinked(self):
        revision = self.status()['deletion_revision']
        temporary = self.out / '.organizer/deletions' / ('.write-' + 'e' * 32)
        temporary.write_bytes(b'partial private write')
        temporary.chmod(0o600)
        original_open = os.open

        def replace_before_open(path, *args, **kwargs):
            if path == temporary.name:
                temporary.unlink()
                temporary.write_bytes(b'replaced file must survive')
                temporary.chmod(0o600)
            return original_open(path, *args, **kwargs)

        with mock.patch.object(os, 'open', replace_before_open):
            status = self.status()
        self.assertFalse(status['deletable'])
        self.assertIn('temporary was replaced', str(status['deletion_reason']))
        self.assertEqual(temporary.read_bytes(), b'replaced file must survive')
        # An unknown replacement is not followed by any destructive work.
        self.assertTrue(Path(self.result['items'][0]['directory']).is_dir())
        self.assertEqual(len(self.manifest()['items']), 2)
        self.assert_sources()

    def test_temporary_name_does_not_authorize_quarantine_or_invalid_journal_cleanup(self):
        revision = self.status()['deletion_revision']
        for folder, name, data in (
                ('.organizer/deleted', '.write-' + 'b' * 32, b'unknown quarantine'),
                ('.organizer/deletions', 'unknown.json', b'unknown journal'),
                ('.organizer/deletions', 'c' * 32 + '.json', b'{}')):
            with self.subTest(folder=folder, name=name):
                path = self.out / folder / name
                path.write_bytes(data)
                path.chmod(0o600)
                self.assertFalse(self.status()['deletable'])
                with self.assertRaises(OrganizerError):
                    self.delete(revision=revision)
                self.assertEqual(path.read_bytes(), data)
                path.unlink()
        self.assertTrue(self.status()['deletable'])
        self.assert_sources()
        self.assert_clean()

    def test_index_write_failure_rolls_back_and_same_revision_retries(self):
        revision = self.status()['deletion_revision']
        original = SecureFS.write_json
        def fail(fs, path, value):
            if path == '.organizer/index.json':
                raise OSError('synthetic ENOSPC')
            return original(fs, path, value)
        with mock.patch.object(SecureFS, 'write_json', fail), self.assertRaises(OrganizerError):
            self.delete(revision=revision)
        self.assertEqual(len(self.manifest()['items']), 2)
        self.assertEqual(self.status()['deletion_revision'], revision)
        self.assertTrue(Path(self.result['items'][0]['video']).exists())
        self.assert_clean()
        self.delete(revision=revision)
        self.assert_sources()

    def test_post_replace_fsync_failure_recovers_committed_deletion_on_retry(self):
        revision = self.status()['deletion_revision']
        original = SecureFS.write_json
        def fail(fs, path, value):
            result = original(fs, path, value)
            if path == '.organizer/index.json':
                raise OSError('synthetic fsync after replace')
            return result
        with mock.patch.object(SecureFS, 'write_json', fail), self.assertRaises(OrganizerError):
            self.delete(revision=revision)
        self.assertEqual(len(self.manifest()['items']), 1)
        self.assertTrue(self.delete(revision=revision)['already_deleted'])
        self.assert_clean()

    def test_post_commit_unlink_failure_leaves_retryable_verified_journal(self):
        revision = self.status()['deletion_revision']
        original = _deletion.os.unlink
        def fail(path, *args, **kwargs):
            if path.endswith('.nfo'):
                raise OSError('synthetic unlink failure')
            return original(path, *args, **kwargs)
        with mock.patch.object(_deletion.os, 'unlink', fail), self.assertRaises(OrganizerError):
            self.delete(revision=revision)
        self.assertEqual(len(self.manifest()['items']), 1)
        self.assertTrue(list((self.out / '.organizer/deletions').iterdir()))
        self.assertTrue(self.delete(revision=revision)['already_deleted'])
        self.assert_sources()
        self.assert_clean()

    def test_quarantine_extra_content_is_removed_without_following_links(self):
        revision = self.status()['deletion_revision']
        with mock.patch.object(_deletion, '_purge', side_effect=OSError('stop GC')):
            with self.assertRaises(OrganizerError):
                self.delete(revision=revision)
        quarantine = next((self.out / '.organizer/deleted').iterdir())
        unknown = quarantine / 'manual.txt'
        unknown.write_bytes(b'Emby sidecar')
        external = self.root / 'quarantine-external'
        external.write_bytes(b'external')
        (quarantine / 'outside-link').symlink_to(external)
        self.assertTrue(self.delete(revision=revision)['already_deleted'])
        self.assertFalse(quarantine.exists())
        self.assertEqual(external.read_bytes(), b'external')

    def test_concurrent_delete_same_revision_is_idempotent(self):
        revision = self.status()['deletion_revision']
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: self.delete(revision=revision), range(2)))
        self.assertTrue(all(r['deleted'] for r in results))
        self.assertEqual(sum(r['already_deleted'] for r in results), 1)
        self.assertEqual(len(self.manifest()['items']), 1)
        self.assert_sources()

    def test_delete_waits_for_same_output_lock_as_organize(self):
        revision = self.status()['deletion_revision']
        started = threading.Event()
        done = threading.Event()
        def worker():
            started.set()
            try:
                return self.delete(revision=revision)
            finally:
                done.set()
        with ThreadPoolExecutor(max_workers=1) as pool:
            with SecureFS(self.out) as fs, fs.lock('.organizer/archive.lock'):
                future = pool.submit(worker)
                self.assertTrue(started.wait(3))
                self.assertFalse(done.wait(0.1))
                self.assertEqual(len(self.manifest()['items']), 2)
            self.assertTrue(future.result(timeout=5)['deleted'])

    def test_nested_declared_files_deleted_with_directory_allowlist(self):
        code = '''def parse(message, options):
    return {"metadata": {"title": "nested", "author": "", "plot": ""}}
def plan(message, parsed, options):
    return {"items": [{"key": "n", "directory": "nested/work", "files": [{"path": "a/b/note.txt", "text": "synthetic", "role": "note"}]}]}
'''
        self.engine.plugins.create('nested', 'Nested', 'nested.py', code)
        result = self.engine.organize('nested', {'chat_id': 8, 'message_id': 1}, {}, self.out)
        revision = self.engine.archive_deletion_status(self.out, result, 0)['deletion_revision']
        self.assertTrue(self.engine.delete_archive_item(self.out, result, 0, revision)['deleted'])
        self.assertFalse(Path(result['items'][0]['directory']).exists())
        self.assertTrue(Path(self.result['items'][0]['video']).exists())
        self.assert_clean()


class DeletionCrashTests(DeleteFixture):
    def crash(self, phase, index, revision):
        script = '''import json, os, sys
from organizer import OrganizerEngine
from organizer._filesystem import SecureFS
state, out, reference, index, revision, phase = json.loads(sys.argv[1])
write = SecureFS.write_json
rename = SecureFS.rename
unlink = os.unlink
rmdir = os.rmdir
fs_unlink = SecureFS.unlink
def crash_write(fs, path, value):
    result = write(fs, path, value)
    if (phase == 'journal' and path.startswith('.organizer/deletions/')) or (phase == 'commit' and path == '.organizer/index.json'):
        os._exit(79)
    return result
def crash_rename(fs, source, target):
    result = rename(fs, source, target)
    if phase == 'rename' and target.startswith('.organizer/deleted/'):
        os._exit(79)
    return result
def crash_unlink(path, *args, **kwargs):
    result = unlink(path, *args, **kwargs)
    if phase == 'unlink' and path == 'message.json':
        os._exit(79)
    return result
def crash_rmdir(path, *args, **kwargs):
    result = rmdir(path, *args, **kwargs)
    if phase == 'rmdir' and len(path) == 32:
        os._exit(79)
    return result
def crash_journal_unlink(fs, path):
    result = fs_unlink(fs, path)
    if phase == 'done' and path.startswith('.organizer/deletions/'):
        os._exit(79)
    return result
SecureFS.write_json = crash_write
SecureFS.rename = crash_rename
SecureFS.unlink = crash_journal_unlink
os.unlink = crash_unlink
os.rmdir = crash_rmdir
OrganizerEngine(state).delete_archive_item(out, reference, index, revision)
'''
        args = [str(self.root / 'state'), str(self.out), self.result, index, revision, phase]
        proc = subprocess.run([sys.executable, '-c', script, json.dumps(args)], capture_output=True, timeout=10)
        self.assertEqual(proc.returncode, 79, proc.stderr.decode())

    def test_real_crash_all_commit_boundaries_with_siblings(self):
        for phase in ('journal', 'rename', 'commit', 'unlink', 'rmdir', 'done'):
            with self.subTest(phase=phase):
                self.result = self.engine.organize('emby', self.message, self.paths, self.out / phase)
                old_out = self.out
                self.out = old_out / phase
                revision = self.status()['deletion_revision']
                self.crash(phase, 0, revision)
                self.recover()
                self.assertEqual(len(self.manifest()['items']), 2 if phase in ('journal', 'rename') else 1)
                self.assertTrue(Path(self.result['items'][1]['poster']).exists())
                self.assertTrue(self.delete(revision=revision)['deleted'])
                self.assert_clean()
                self.assert_sources()
                self.out = old_out

    def test_real_crash_last_item_preserves_commit_detection_and_future_organize(self):
        self.delete()
        for phase in ('rename', 'commit', 'unlink', 'rmdir'):
            with self.subTest(phase=phase):
                # Independent output roots retain real publication/marker identities.
                old_out = self.out
                self.out = old_out / ('last-' + phase)
                self.result = self.engine.organize('emby', self.message, self.paths, self.out)
                self.delete()
                revision = self.status(1)['deletion_revision']
                self.crash(phase, 1, revision)
                self.recover()
                self.assertEqual(len(self.manifest()['items']), 1 if phase == 'rename' else 0)
                self.assertTrue(self.delete(1, revision)['deleted'])
                self.assertEqual(self.engine.organize('emby', self.message, {}, self.out)['items'], [])
                self.assert_clean()
                self.assert_sources()
                self.out = old_out


if __name__ == '__main__':
    unittest.main()
