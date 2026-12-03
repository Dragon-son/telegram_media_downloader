"""Service regressions with real engine and temporary jobs/config/files only."""
import copy
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from organizer import OrganizerEngine
from organizer._filesystem import SecureFS
from organizer_control import ConfigStore, JobStore
from organizer_control.errors import ConflictError, NotFoundError, ValidationError
from organizer_control.service import ManagementService


ARCHIVE_PLUGIN = '''
def parse(message, options):
    title = message["caption"].splitlines()[0]
    return {"metadata": {"title": title, "author": "测试作者", "plot": "测试简介"}}

def plan(message, parsed, options):
    return {"items": [
        {"key": "work-1", "title": parsed["metadata"]["title"], "author": parsed["metadata"]["author"],
         "plot": parsed["metadata"]["plot"], "directory": "Test Library/work-1",
         "metadata": {"rating": "PG", "test_fixture": True},
         "files": [{"path": "movie.mp4", "media_id": message["media"][0]["id"], "role": "video"},
                   {"path": "poster.jpg", "media_id": message["media"][2]["id"], "role": "poster"},
                   {"path": "description.txt", "text": message["caption"], "role": "text"},
                   {"path": "message.json", "text": "{}", "role": "text"}]},
        {"key": "work-2", "title": "Sibling", "author": "测试作者", "plot": "测试简介",
         "directory": "Test Library/work-2", "metadata": {"rating": "PG"},
         "files": [{"path": "movie.mp4", "media_id": message["media"][1]["id"], "role": "video"},
                   {"path": "poster.jpg", "media_id": message["media"][2]["id"], "role": "poster"},
                   {"path": "description.txt", "text": message["caption"], "role": "text"},
                   {"path": "message.json", "text": "{}", "role": "text"}]},
    ]}
'''


class ArchiveDeletionServiceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='organizer-delete-service-')
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.out = self.root / 'archive'
        self.config = ConfigStore(self.root / 'config.yaml')
        self.jobs = JobStore(self.root / 'jobs.sqlite3')
        self.engine = OrganizerEngine(self.root / 'engine-state')
        # A private production package may seed its optional editable default.
        # This isolated fixture explicitly installs its own deterministic rule.
        if any(plugin['id'] == 'emby' for plugin in self.engine.plugins.list()):
            current = self.engine.plugins.get('emby')
            self.engine.plugins.update('emby', ARCHIVE_PLUGIN,
                                       expected_version=current['version'])
        else:
            self.engine.plugins.create('emby', 'Isolated Emby fixture', 'emby.py', ARCHIVE_PLUGIN)
        self.service = ManagementService(self.config, self.engine, self.jobs, state_dir=self.root / 'control-state')
        self.message = {'chat_id': 7, 'message_id': 42, 'media_group_id': 'album',
                        'caption': '作品\n社区作者： #作者\n正文', 'media': [
                            {'id': '1', 'type': 'video', 'file_name': 'a.mp4', 'size': 3},
                            {'id': '2', 'type': 'video', 'file_name': 'b.mov', 'size': 3},
                            {'id': '3', 'type': 'photo', 'file_name': 'poster.jpg', 'size': 8}]}
        self.paths = {}
        for media in self.message['media']:
            path = self.root / media['file_name']
            path.write_bytes(b'\xff\xd8\xffphoto' if media['id'] == '3' else b'123')
            self.paths[media['id']] = str(path)
        self.result = self.engine.organize('emby', self.message, self.paths, self.out)
        self.job = self.persist(self.result)

    def persist(self, result):
        job = self.jobs.enqueue('organize', snapshot={'output_dir': str(self.out)})
        return self.jobs.update(job['id'], status='completed', result=result)

    def entry(self, index=0):
        return next(e for e in self.service.archives()['archives'] if e['index'] == index)

    def spec(self, index=0):
        return {'delete_files': True, 'expected_revision': self.entry(index)['deletion_revision']}

    def test_delete_persists_marks_duplicate_jobs_and_keeps_sibling_poster(self):
        old = copy.deepcopy(self.result)
        old['source']['caption'] = 'old caption, same source identity'
        duplicate = self.persist(old)
        # Newest valid history remains the selected list entry.
        current = self.persist(self.result)
        entry = self.entry()
        self.assertTrue(entry['deletable'])
        self.assertEqual(len(entry['deletion_revision']), 64)
        self.assertIsNone(entry['deletion_reason'])
        result = self.service.delete_archive(entry['job_id'], entry['index'], self.spec())
        self.assertEqual(result, {'deleted': True, 'already_deleted': False, 'job_id': current['id'], 'index': 0})
        self.assertEqual(self.service.archives()['total'], 1)
        for job in (self.job, duplicate, current):
            stored = self.jobs.get(job['id'])
            self.assertTrue(stored['result']['items'][0]['archive_deleted'])
            self.assertNotIn('archive_deleted', stored['result']['items'][1])
            self.assertEqual(stored['status'], 'completed')
        for job in (self.job, current):
            data, mimetype = self.service.poster(job['id'], 1)
            self.assertEqual((data, mimetype), (b'\xff\xd8\xffphoto', 'image/jpeg'))
        with self.assertRaises(NotFoundError):
            self.service.poster(self.job['id'], 0)
        self.jobs = JobStore(self.root / 'jobs.sqlite3')
        restarted = ManagementService(self.config, OrganizerEngine(self.root / 'engine-state'),
                                      self.jobs, state_dir=self.root / 'control-state')
        self.assertEqual(restarted.archives()['total'], 1)
        self.assertFalse(Path(self.result['items'][0]['directory']).exists())
        self.assertEqual(Path(self.paths['1']).read_bytes(), b'123')

    def test_crash_between_engine_commit_and_job_mark_does_not_revive_and_can_retry(self):
        spec = self.spec()
        with mock.patch.object(JobStore, 'mark_archive_deleted', side_effect=OSError('SQL unavailable')):
            with self.assertRaises(OSError):
                self.service.delete_archive(self.job['id'], 0, spec)
        self.assertNotIn('archive_deleted', self.jobs.get(self.job['id'])['result']['items'][0])
        self.assertEqual(self.service.archives()['total'], 1)
        # An additional delayed job completion with the old manifest is not authority.
        duplicate = self.persist(self.result)
        self.assertEqual(self.service.archives()['total'], 1)
        result = self.service.delete_archive(self.job['id'], 0, spec)
        self.assertTrue(result['already_deleted'])
        self.assertTrue(self.jobs.get(duplicate['id'])['result']['items'][0]['archive_deleted'])

    def test_last_delete_has_no_visible_archive_after_restart_or_late_history(self):
        self.service.delete_archive(self.job['id'], 0, self.spec())
        spec = self.spec(1)
        self.service.delete_archive(self.job['id'], 1, spec)
        self.persist(self.result)
        empty = {'archives': [], 'total': 0, 'unfiltered_total': 0, 'offset': 0,
                 'query': {'q': '', 'search_field': 'all', 'sort': 'archived_at',
                           'direction': 'desc', 'source_types': [], 'source_ids': [],
                           'plugin_ids': [], 'rule_ids': [], 'plugin_filters': {}}}
        self.assertEqual(self.service.archives(), empty)
        fresh = ManagementService(self.config, OrganizerEngine(self.root / 'engine-state'),
                                 JobStore(self.root / 'jobs.sqlite3'), state_dir=self.root / 'control-state')
        self.assertEqual(fresh.archives(), empty)
        self.assertTrue(fresh.delete_archive(self.job['id'], 1, spec)['already_deleted'])

    def crash_delete(self, phase, index, revision):
        # os._exit bypasses Python exception recovery/finally, like a killed worker.
        script = '''import json, os, sys
from organizer import OrganizerEngine
from organizer._filesystem import SecureFS
from organizer_control import ConfigStore, JobStore
from organizer_control.service import ManagementService
root, job_id, index, revision, phase = json.loads(sys.argv[1])
service = ManagementService(ConfigStore(root + '/config.yaml'),
    OrganizerEngine(root + '/engine-state'), JobStore(root + '/jobs.sqlite3'),
    state_dir=root + '/control-state')
write_json, rename, replace, write, unlink = SecureFS.write_json, SecureFS.rename, os.replace, os.write, os.unlink

def folder(fd):
    return os.readlink('/proc/self/fd/' + str(fd))

def crash_write_json(fs, path, value):
    result = write_json(fs, path, value)
    if phase == 'commit' and path == '.organizer/index.json':
        os._exit(79)
    return result

def crash_rename(fs, source, target):
    result = rename(fs, source, target)
    if phase == 'quarantine' and target.startswith('.organizer/deleted/'):
        os._exit(79)
    return result

def crash_replace(source, target, *args, **kwargs):
    parent = folder(kwargs['dst_dir_fd'])
    if ((phase == 'journal-temp' and parent == root + '/archive/.organizer/deletions') or
            (phase == 'index-temp' and parent == root + '/archive/.organizer' and target == 'index.json')):
        os._exit(79)
    result = replace(source, target, *args, **kwargs)
    if phase == 'index-replaced' and parent == root + '/archive/.organizer' and target == 'index.json':
        os._exit(79)  # commit visible, before write_bytes fsyncs the parent
    return result

def crash_write(fd, data):
    if phase == 'journal-partial' and folder(fd).startswith(root + '/archive/.organizer/deletions/.write-'):
        write(fd, data[:max(1, len(data) // 2)])
        os._exit(79)
    return write(fd, data)

def crash_unlink(path, *args, **kwargs):
    result = unlink(path, *args, **kwargs)
    if phase == 'gc' and path == 'message.json':
        os._exit(79)
    return result

SecureFS.write_json, SecureFS.rename = crash_write_json, crash_rename
os.replace, os.write, os.unlink = crash_replace, crash_write, crash_unlink
service.delete_archive(job_id, index, {'delete_files': True, 'expected_revision': revision})
'''
        args = [str(self.root), self.job['id'], index, revision, phase]
        process = subprocess.run([sys.executable, '-c', script, json.dumps(args)],
                                 capture_output=True, timeout=15)
        self.assertEqual(process.returncode, 79, process.stderr.decode())

    def restarted_client(self):
        from module.organizer_web import create_app
        self.config = ConfigStore(self.root / 'config.yaml')
        self.config.update_settings({'web_login_secret': 'isolated-deletion-fixture'})
        self.engine = OrganizerEngine(self.root / 'engine-state')
        self.jobs = JobStore(self.root / 'jobs.sqlite3')
        self.service = ManagementService(self.config, self.engine, self.jobs,
                                         state_dir=self.root / 'control-state')
        client = create_app(self.service).test_client()
        csrf = client.get('/api/organizer/status').get_json()['csrf_token']
        login = client.post('/api/organizer/auth/login', json={'password': 'isolated-deletion-fixture'},
                            headers={'X-CSRF-Token': csrf})
        self.assertEqual(login.status_code, 200, login.get_json())
        return client

    def assert_public_crash_recovery(self, phase, *, last=False):
        if last:
            self.service.delete_archive(self.job['id'], 0, self.spec())
        index = 1 if last else 0
        spec = self.spec(index)
        committed = phase in ('commit', 'gc', 'index-replaced')
        # With no duplicate to revisit the target, even a sibling-triggered late
        # rollback would otherwise omit this item from the first public response.
        duplicate = self.persist(self.result) if committed else self.job
        original_index = json.loads((self.out / '.organizer/index.json').read_text())
        original_manifest = next(iter(original_index['archives'].values()))
        target = self.result['items'][index]
        sibling = self.result['items'][1] if not last else None
        sibling_files = {f['path']: (Path(f['path']).stat().st_ino, Path(f['path']).read_bytes())
                         for f in sibling['files']} if sibling else {}
        sources = {path: Path(path).read_bytes() for path in self.paths.values()}
        self.crash_delete(phase, index, spec['expected_revision'])
        journals, quarantine = self.out / '.organizer/deletions', self.out / '.organizer/deleted'
        # Prove that the injected crash reached the intended on-disk boundary.
        self.assertEqual(len(list(journals.glob('*.json'))), 0 if phase.startswith('journal-') else 1)
        self.assertEqual(len(list(quarantine.iterdir())), 0 if phase.startswith('journal-') else 1)
        if phase.startswith('journal-'):
            self.assertEqual(len(list(journals.glob('.write-*'))), 1)
        if phase == 'index-temp':
            self.assertEqual(len(list((self.out / '.organizer').glob('.write-*'))), 1)

        # Recovery must be reached by a fresh real service's public GET, never _recover().
        client = self.restarted_client()
        response = client.get('/api/organizer/archives?limit=1')
        self.assertEqual(response.status_code, 200, response.get_json())
        listing = response.get_json()
        expected_count = (1 if last else 2) - int(committed)
        self.assertEqual(listing['total'], expected_count, listing)
        self.assertEqual(list(journals.iterdir()), [])
        self.assertEqual(list(quarantine.iterdir()), [])
        self.assertEqual(list((self.out / '.organizer').glob('.write-*')), [])
        recovered_index = json.loads((self.out / '.organizer/index.json').read_text())
        manifest = next(iter(recovered_index['archives'].values()))
        self.assertEqual(manifest['_txn'], original_manifest['_txn'])
        self.assertEqual(Path(target['directory']).exists(), not committed)
        if committed:
            self.assertNotIn(target['key'], [i['key'] for i in manifest['items']])
            self.assertEqual(manifest['_deleted'][target['key']]['revision'], spec['expected_revision'])
        else:
            self.assertEqual(recovered_index, original_index)
            restored = self.entry(index)
            self.assertTrue(restored['deletable'], restored)
            self.assertEqual(restored['deletion_revision'], spec['expected_revision'])
        for path, saved in sibling_files.items():
            self.assertEqual((Path(path).stat().st_ino, Path(path).read_bytes()), saved)
        for path, data in sources.items():
            self.assertEqual(Path(path).read_bytes(), data)
        for job in (self.job, duplicate):
            stored = self.jobs.get(job['id'])
            self.assertEqual(stored['status'], 'completed')
            self.assertEqual(stored['result']['source'], self.result['source'])
            self.assertEqual(len(stored['result']['items']), 2)  # stable audit offsets
            self.assertEqual(bool(stored['result']['items'][index].get('archive_deleted')), committed)
        # Late completion of a historical job must not reintroduce a committed deletion.
        late = self.persist(self.result)
        self.assertEqual(client.get('/api/organizer/archives').get_json()['total'], expected_count)
        if committed:
            self.assertTrue(self.jobs.get(late['id'])['result']['items'][index]['archive_deleted'])
            self.assertTrue(self.service.delete_archive(self.job['id'], index, spec)['already_deleted'])
        else:
            self.assertTrue(self.service.delete_archive(self.job['id'], index, spec)['deleted'])
        self.assertFalse(Path(target['directory']).exists())
        self.assertEqual(list(journals.iterdir()), [])
        self.assertEqual(list(quarantine.iterdir()), [])

    def test_public_archives_recovers_precommit_crash_with_siblings(self):
        self.assert_public_crash_recovery('quarantine')

    def test_public_archives_recovers_precommit_crash_last_item(self):
        self.assert_public_crash_recovery('quarantine', last=True)

    def test_public_archives_recovers_postcommit_crash_with_siblings(self):
        self.assert_public_crash_recovery('commit')

    def test_public_archives_recovers_postcommit_crash_last_item(self):
        self.assert_public_crash_recovery('commit', last=True)

    def test_public_archives_recovers_partial_gc_with_siblings(self):
        self.assert_public_crash_recovery('gc')

    def test_public_archives_recovers_partial_gc_last_item(self):
        self.assert_public_crash_recovery('gc', last=True)

    def test_public_archives_recovers_unpublished_journal_write(self):
        self.assert_public_crash_recovery('journal-temp', last=True)

    def test_public_archives_recovers_partial_unpublished_journal_write(self):
        self.assert_public_crash_recovery('journal-partial')

    def test_public_archives_recovers_unpublished_index_write(self):
        self.assert_public_crash_recovery('index-temp', last=True)

    def test_public_archives_recovers_index_replace_before_directory_fsync_with_siblings(self):
        self.assert_public_crash_recovery('index-replaced')

    def test_public_archives_recovers_index_replace_before_directory_fsync_last_item(self):
        self.assert_public_crash_recovery('index-replaced', last=True)

    def test_public_archives_finishes_folder_delete_after_crash_with_extra_content(self):
        spec = self.spec()
        self.crash_delete('commit', 0, spec['expected_revision'])
        journals = self.out / '.organizer/deletions'
        quarantine = next((self.out / '.organizer/deleted').iterdir())
        unknown = quarantine / 'manual.txt'
        unknown.write_bytes(b'keep unknown synthetic bytes')
        client = self.restarted_client()
        response = client.get('/api/organizer/archives')
        self.assertEqual(response.status_code, 200, response.get_json())
        self.assertEqual(response.get_json()['total'], 1)
        self.assertFalse(unknown.exists())
        self.assertEqual(list(journals.iterdir()), [])
        self.assertEqual(list((self.out / '.organizer/deleted').iterdir()), [])
        self.assertTrue(self.jobs.get(self.job['id'])['result']['items'][0]['archive_deleted'])
        self.assertTrue(Path(self.result['items'][1]['directory']).is_dir())

    def test_public_archives_large_video_polls_read_bounded_bytes_and_delete_ignores_changed_contents(self):
        message = copy.deepcopy(self.message)
        message.update(chat_id=99, message_id=100, media_group_id='large')
        paths = {}
        for media in message['media']:
            path = self.root / ('large-' + media['file_name'])
            path.write_bytes(b'v' * (16 * 1024 * 1024) if media['type'] == 'video' else b'\xff\xd8\xffphoto')
            media['size'] = path.stat().st_size
            paths[media['id']] = str(path)
        result = self.engine.organize('emby', message, paths, self.out)
        job = self.persist(result)
        original_read = os.read
        read_bytes = {'total': 0, 'large_media': 0}

        def measured_read(fd, amount):
            data = original_read(fd, amount)
            read_bytes['total'] += len(data)
            if os.fstat(fd).st_size >= 16 * 1024 * 1024:
                read_bytes['large_media'] += len(data)
            return data

        with mock.patch.object(os, 'read', measured_read):
            polls = [self.service.archives(limit=1) for _ in range(4)]
        self.assertTrue(all(poll['total'] == 4 and len(poll['archives']) == 1 for poll in polls), polls)
        self.assertEqual(read_bytes['large_media'], 0, read_bytes)
        self.assertLess(read_bytes['total'], 1024 * 1024, read_bytes)
        print('public archive polls (4 x limit=1, 2 x 16MiB videos):', read_bytes)
        entry = polls[0]['archives'][0]
        self.assertEqual(entry['job_id'], job['id'])
        self.assertEqual({poll['archives'][0]['deletion_revision'] for poll in polls}, {entry['deletion_revision']})
        video = Path(result['items'][entry['index']]['video'])
        before = video.stat()
        with video.open('r+b') as stream:
            stream.write(b'x')
        os.utime(video, ns=(before.st_atime_ns, before.st_mtime_ns))
        self.assertEqual((video.stat().st_ino, video.stat().st_size, video.stat().st_mtime_ns),
                         (before.st_ino, before.st_size, before.st_mtime_ns))
        # Folder identity is unchanged; media bytes are intentionally not part of delete authorization.
        after = self.service.archives(limit=1)['archives'][0]
        self.assertEqual(after['deletion_revision'], entry['deletion_revision'])
        before_index = (self.out / '.organizer/index.json').read_bytes()
        read_bytes.update(total=0, large_media=0)
        with mock.patch.object(os, 'read', measured_read):
            outcome = self.service.delete_archive(job['id'], entry['index'], {
                'delete_files': True, 'expected_revision': entry['deletion_revision']})
        self.assertTrue(outcome['deleted'])
        self.assertEqual(read_bytes['large_media'], 0, read_bytes)
        self.assertNotEqual((self.out / '.organizer/index.json').read_bytes(), before_index)
        self.assertFalse(Path(result['items'][entry['index']]['directory']).exists())
        self.assertTrue(Path(result['items'][1 - entry['index']]['directory']).is_dir())
        self.assertEqual(list((self.out / '.organizer/deletions').iterdir()), [])
        self.assertEqual(list((self.out / '.organizer/deleted').iterdir()), [])

    def test_local_paths_false_delete_missing_or_bad_revision_are_rejected(self):
        spec = self.spec()
        for body in ({}, {'delete_files': False, 'expected_revision': spec['expected_revision']},
                     {'delete_files': 1, 'expected_revision': spec['expected_revision']},
                     {'delete_files': True}, {'delete_files': True, 'expected_revision': None},
                     {'delete_files': True, 'expected_revision': 'bad'},
                     dict(spec, directory=self.paths['1']), dict(spec, path=self.paths['1'])):
            with self.subTest(body=body), self.assertRaises(ValidationError):
                self.service.delete_archive(self.job['id'], 0, body)
        for index in (-1, 9, True):
            with self.assertRaises(NotFoundError):
                self.service.delete_archive(self.job['id'], index, spec)
        self.assertEqual(self.service.archives()['total'], 2)

    def test_old_revision_is_conflict_and_never_deletes_refreshed_record(self):
        spec = self.spec()
        self.result = self.engine.organize('emby', self.message, {}, self.out)
        current = self.persist(self.result)
        with self.assertRaises(ConflictError):
            self.service.delete_archive(current['id'], 0, spec)
        self.assertEqual(self.service.archives()['total'], 2)

    def test_legacy_compatible_manifest_is_visible_but_not_deletable(self):
        directory = self.out / 'legacy'
        directory.mkdir()
        poster = directory / 'poster.jpg'
        poster.write_bytes(b'\xff\xd8\xfflegacy')
        item = {'title': 'Legacy', 'directory': str(directory), 'poster': str(poster)}
        (directory / 'manifest.json').write_text(json.dumps(item))
        job = self.persist({'items': [item]})
        entry = next(e for e in self.service.archives()['archives'] if e['job_id'] == job['id'])
        self.assertEqual('emby', entry['plugin_id'])
        self.assertFalse(entry['deletable'])
        self.assertIsNone(entry['deletion_revision'])
        self.assertIn('兼容 manifest', entry['deletion_reason'])
        with self.assertRaises(ConflictError):
            self.service.delete_archive(job['id'], 0, {
                'delete_files': True, 'expected_revision': 'a' * 64})
        self.assertTrue(poster.exists())

    def test_real_engine_record_cannot_fall_back_to_spoofed_legacy_sidecar(self):
        selected = self.result['items'][0]
        (Path(selected['directory']) / 'manifest.json').write_text(json.dumps(selected))
        with SecureFS(self.out) as fs:
            index = fs.read_json('.organizer/index.json')
            manifest = next(iter(index['archives'].values()))
            manifest['items'].pop(0)
            fs.write_json('.organizer/index.json', index)
        self.assertEqual(self.service.archives()['total'], 1)
        with self.assertRaises(NotFoundError):
            self.service.poster(self.job['id'], 0)

    def test_missing_item_without_complete_tombstone_does_not_mark_audit_deleted(self):
        with SecureFS(self.out) as fs:
            index = fs.read_json('.organizer/index.json')
            assert isinstance(index, dict)
            manifest = next(iter(index['archives'].values()))
            removed = manifest['items'].pop(0)
            for receipt in ({}, {'revision': 'a' * 64},
                            {'transaction': 'invalid', 'revision': 'a' * 64, 'journal_digest': 'b' * 64}):
                with self.subTest(receipt=receipt):
                    manifest['_deleted'] = {removed['key']: receipt}
                    fs.write_json('.organizer/index.json', index)
                    self.assertEqual(self.service.archives()['total'], 1)
                    self.assertNotIn('archive_deleted', self.jobs.get(self.job['id'])['result']['items'][0])
                    self.assertTrue(Path(removed['directory']).is_dir())

    def test_unmanaged_file_does_not_block_deleting_its_work_folder(self):
        spec = self.spec()
        unknown = Path(self.result['items'][0]['directory']) / 'keep.txt'
        unknown.write_bytes(b'keep')
        entry = self.entry()
        self.assertTrue(entry['deletable'], entry)
        outcome = self.service.delete_archive(self.job['id'], 0, spec)
        self.assertTrue(outcome['deleted'])
        self.assertFalse(unknown.exists())


if __name__ == '__main__':
    unittest.main()
