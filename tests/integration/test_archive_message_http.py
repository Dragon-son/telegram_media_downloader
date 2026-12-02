"""Offline cross-component HTTP acceptance using real engine/SQLite/temp media.

No Telegram client, production path, account or session is touched. Synthetic
bytes exercise archive IO/ownership, not video decoding or remote downloads.
"""
import copy
import hashlib
import tempfile
import unittest
from pathlib import Path

from module.organizer_web import create_app
from organizer import OrganizerEngine
from organizer_control import ConfigStore, JobStore
from organizer_control.service import ManagementService


class ArchiveMessageHTTPAcceptance(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='archive-message-http-')
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.output = self.root / 'archive'
        self.state = self.root / 'state'
        self.config = ConfigStore(self.root / 'config.yaml', state_dir=self.state)
        self.config.update_settings({'save_path': str(self.output)})
        self.jobs = JobStore(self.state / 'jobs.sqlite3')
        self.engine = OrganizerEngine(self.state)
        self.service = ManagementService(self.config, self.engine, self.jobs, state_dir=self.state)
        self.client = create_app(self.service).test_client()
        status = self.client.get('/api/organizer/status').get_json()
        self.csrf = status['csrf_token']
        setup = self.write('POST', '/auth/setup', {
            'setup_token': (self.state / 'bootstrap.token').read_text().strip(),
            'password': 'isolated-http-acceptance-password'})
        self.assertEqual(200, setup.status_code)
        self.csrf = setup.get_json()['csrf_token']
        self.message = {'chat_id': -10012345, 'message_id': 10, 'media_group_id': 'synthetic-album',
                        'chat_title': '明确的本地测试数据', 'caption': '测试作品\n社区作者： #测试作者\n正文',
                        'media': [{'id': '10', 'type': 'video', 'file_name': 'a.mp4', 'size': 3},
                                  {'id': '11', 'type': 'video', 'file_name': 'b.mp4', 'size': 3},
                                  {'id': '12', 'type': 'photo', 'file_name': 'poster.jpg', 'size': 8}]}
        self.paths = {}
        for item in self.message['media']:
            path = self.root / item['file_name']
            path.write_bytes(b'\xff\xd8\xffphoto' if item['type'] == 'photo' else b'123')
            self.paths[item['id']] = str(path)
        self.source_digests = {key: hashlib.sha256(Path(path).read_bytes()).hexdigest()
                               for key, path in self.paths.items()}
        self.result = self.engine.organize('emby', self.message, self.paths, self.output)
        self.job = self.persist('complete-1', 'completed', self.result)

    def write(self, method, path, body):
        return self.client.open('/api/organizer' + path, method=method, json=body,
                                headers={'X-CSRF-Token': self.csrf})

    def persist(self, key, status, result=None):
        row = self.jobs.enqueue('telegram_message', 'synthetic-source',
                                payload={'message': copy.deepcopy(self.message), 'stage': 'download',
                                         'media_message_ids': [10, 11, 12],
                                         'downloaded_media_paths': self.paths if status == 'completed' else {}},
                                source={key: self.message[key] for key in ('chat_id', 'message_id', 'media_group_id')},
                                snapshot={'output_dir': str(self.output)}, dedupe_key=key)
        return self.jobs.update(row['id'], status=status, result=result,
                                error='synthetic download failure' if status == 'failed' else None)

    def test_real_http_delete_single_item_keeps_sibling_cache_and_audit_after_restart(self):
        self.persist('duplicate-complete', 'completed', self.result)
        archives = self.client.get('/api/organizer/archives').get_json()
        self.assertEqual(2, archives['total'])
        selected = next(item for item in archives['archives'] if item['index'] == 0)
        sibling = next(item for item in archives['archives'] if item['index'] == 1)
        saved_sibling = {item['path']: Path(item['path']).read_bytes() for item in self.result['items'][1]['files']}
        spec = {'delete_files': True, 'expected_revision': selected['deletion_revision']}
        route = '/archives/{}/{}'.format(selected['job_id'], selected['index'])
        denied = self.client.delete('/api/organizer' + route, json=spec)
        self.assertEqual(403, denied.status_code)
        self.assertTrue(Path(selected['directory']).is_dir())
        invalid = self.write('DELETE', route, dict(spec, path=self.paths['10']))
        self.assertEqual(400, invalid.status_code)
        response = self.write('DELETE', route, spec)
        self.assertEqual(200, response.status_code, response.get_json())
        self.assertTrue(response.get_json()['deleted'])
        listed = self.client.get('/api/organizer/archives').get_json()
        self.assertEqual(1, listed['total'])
        self.assertEqual(sibling['directory'], listed['archives'][0]['directory'])
        self.assertFalse(Path(selected['directory']).exists())
        self.assertEqual(200, self.client.get(sibling['poster_url']).status_code)
        self.assertEqual(404, self.client.get(selected['poster_url']).status_code)
        self.assertEqual(saved_sibling, {path: Path(path).read_bytes() for path in saved_sibling})
        self.assertEqual(self.source_digests, {key: hashlib.sha256(Path(path).read_bytes()).hexdigest()
                                              for key, path in self.paths.items()})
        self.assertTrue(self.jobs.get(self.job['id'])['result']['items'][0]['archive_deleted'])
        reopened = ManagementService(self.config, OrganizerEngine(self.state),
                                     JobStore(self.state / 'jobs.sqlite3'), state_dir=self.state)
        self.assertEqual(1, reopened.archives()['total'])
        # Late completion of a pre-delete job cannot resurrect a tombstoned work.
        self.persist('late-complete', 'completed', self.result)
        self.assertEqual(1, reopened.archives()['total'])

    def test_real_http_group_filter_preserves_children_and_retry_targets_actual_job(self):
        failed = self.persist('failed-attempt', 'failed')
        # Same message ID from another channel is a different group.
        other = self.jobs.enqueue('telegram_message', payload={'message': dict(self.message, chat_id=-100999)},
                                  source={'chat_id': -100999, 'message_id': 10, 'media_group_id': 'synthetic-album'},
                                  dedupe_key='other-chat')
        grouped = self.client.get('/api/organizer/jobs?group_by=message&status=failed&limit=1').get_json()
        self.assertEqual('message', grouped['group_by'])
        self.assertEqual(1, grouped['total'])
        row = grouped['jobs'][0]
        self.assertEqual(10, row['message_id'])
        self.assertEqual({failed['id'], self.job['id']}, set(row['job_ids']))
        self.assertEqual(3, row['file_count'])
        self.assertEqual(2, len(row['jobs']))
        flat = self.client.get('/api/organizer/jobs').get_json()
        self.assertEqual(3, flat['total'])
        self.assertEqual(2, self.client.get('/api/organizer/jobs?group_by=message').get_json()['total'])
        retry = self.write('POST', '/jobs/' + failed['id'] + '/retry', {})
        self.assertEqual(202, retry.status_code)
        actual = self.client.get('/api/organizer/jobs/' + failed['id']).get_json()['job']
        self.assertEqual('queued', actual['status'])
        self.assertEqual(1, actual['attempts'])
        self.assertEqual('queued', self.jobs.get(other['id'])['status'])
        self.assertEqual(0, self.client.get('/api/organizer/jobs?group_by=message&status=failed').get_json()['total'])
