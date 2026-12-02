"""Contract integration with the actual standard-library organizer engine."""
import json
import tempfile
import unittest
from pathlib import Path

from organizer import OrganizerEngine
from organizer_control import ConfigStore, JobStore
from organizer_control.service import ManagementService
from module.organizer_web import create_app


class RealEngineHTTPTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.state = self.root / 'state'
        self.state.mkdir()
        self.output = self.root / 'archives'
        self.config = ConfigStore(self.root / 'config.yaml')
        self.config.update_settings({'web_login_secret': 'test-fixture-not-production', 'save_path': str(self.output)})
        self.engine = OrganizerEngine(self.state)
        self.jobs = JobStore(self.state / 'jobs.sqlite3')
        self.service = ManagementService(self.config, self.engine, self.jobs, state_dir=self.state)
        self.client = create_app(self.service).test_client()
        self.csrf = self.client.get('/api/organizer/status').get_json()['csrf_token']
        login = self.post('/auth/login', {'password': 'test-fixture-not-production'})
        self.assertEqual(200, login.status_code)
        self.csrf = login.get_json()['csrf_token']
        self.message = {'chat_id': -100987, 'message_id': 12, 'media_group_id': 'fixture-album',
                        'caption': '真实引擎测试标题\n社区作者： #测试作者\n第一行剧情\n第二行 #剧情标签',
                        'media': [{'id': '12', 'type': 'photo', 'file_name': 'poster.jpg'},
                                  {'id': '13', 'type': 'video', 'file_name': 'movie.mkv'}]}

    def post(self, path, data, method='POST'):
        return self.client.open('/api/organizer' + path, method=method, json=data,
                                headers={'X-CSRF-Token': self.csrf})

    def test_real_seed_preview_versions_and_sandbox_validation(self):
        listing = self.client.get('/api/organizer/plugins').get_json()['plugins']
        self.assertTrue(any(p['id'] == 'emby' for p in listing))
        response = self.post('/plugins/emby/preview', self.message)
        self.assertEqual(200, response.status_code, response.get_json())
        metadata = response.get_json()['metadata']
        self.assertEqual('测试作者', metadata['author'])
        self.assertEqual('第一行剧情\n第二行 #剧情标签', metadata['plot'])
        self.assertEqual(1, len(response.get_json()['items']))
        bad = self.post('/plugins/validate', {'code': 'import os\ndef parse(message, options): return {}'})
        self.assertFalse(bad.get_json()['valid'])

    def test_real_crud_rename_rollback_and_stale_version(self):
        original = self.engine.plugins.get('emby')['code']
        created = self.post('/plugins', {'id': 'custom.rule', 'name': '自定义', 'filename': 'custom.py', 'code': original})
        self.assertEqual(201, created.status_code, created.get_json())
        changed_code = original + '\n# user edit retained\n'
        changed = self.post('/plugins/custom.rule', {'code': changed_code, 'expected_version': 1}, 'PUT')
        self.assertEqual(2, changed.get_json()['plugin']['version'])
        stale = self.post('/plugins/custom.rule', {'code': original, 'expected_version': 1}, 'PUT')
        self.assertEqual(409, stale.status_code)
        renamed = self.post('/plugins/custom.rule/rename', {'name': '改名', 'filename': 'custom_renamed.py'})
        self.assertEqual('custom.rule', renamed.get_json()['plugin']['id'])
        self.assertEqual(changed_code, (self.state / 'data/plugins/custom.rule/settings/custom_renamed.py').read_text())
        restored = self.post('/plugins/custom.rule/rollback', {'version': 1})
        self.assertEqual(original, restored.get_json()['plugin']['code'])
        self.assertEqual(original, self.engine.plugins.get('custom.rule')['code'])
        preview = self.post('/plugins/custom.rule/preview', {'message': self.message, 'options': {'plugin_version': 1}})
        self.assertEqual(1, preview.get_json()['plugin_version'])

    def _archive(self):
        photo, video = self.root / 'photo.jpg', self.root / 'video.mkv'
        # Deliberately tiny non-production fixture media; no network/transcoding occurs.
        photo.write_bytes(b'\xff\xd8\xff\xe0isolated-poster-fixture')
        video.write_bytes(b'isolated-video-fixture')
        result = self.engine.organize('emby', self.message, {'12': str(photo), '13': str(video)}, self.output)
        job = self.jobs.enqueue('organize', payload={'message': self.message}, source=self.message,
                                snapshot={'output_dir': str(self.output)}, plugin_id='emby', plugin_version=1)
        self.jobs.update(job['id'], status='completed', progress=100, result=result)
        return job, result, photo.read_bytes()

    def test_real_manifest_archive_poster_and_tamper_rejection(self):
        job, result, photo = self._archive()
        archives = self.client.get('/api/organizer/archives').get_json()
        self.assertEqual(1, archives['total'], archives)
        response = self.client.get(archives['archives'][0]['poster_url'])
        self.assertEqual(200, response.status_code)
        self.assertEqual(photo, response.data)
        response.close()
        marker_path = Path(result['items'][0]['directory']) / '.organizer-item.json'
        marker = json.loads(marker_path.read_text())
        marker['transaction'] = 'tampered'
        marker_path.write_text(json.dumps(marker))
        self.assertEqual(404, self.client.get('/api/organizer/archives/' + job['id'] + '/0/poster').status_code)

    def test_archive_metadata_duplicates_are_not_double_counted(self):
        _, result, _ = self._archive()
        duplicate = self.jobs.enqueue('metadata_refresh', snapshot={'output_dir': str(self.output)})
        self.jobs.update(duplicate['id'], status='completed', result=result)
        archives = self.client.get('/api/organizer/archives').get_json()
        self.assertEqual(1, archives['total'])
        self.assertEqual(duplicate['id'], archives['archives'][0]['job_id'])

    def test_missing_engine_is_explicit_unavailable_not_fake(self):
        self.service.engine = None
        response = self.client.get('/api/organizer/plugins')
        self.assertEqual(503, response.status_code)
        self.assertIn('error', response.get_json())
        self.assertNotIn('plugins', response.get_json())
        self.assertFalse(self.client.get('/api/organizer/status').get_json()['runtime']['connected'])


    def test_http_queue_to_real_engine_via_injected_telegram_fixture(self):
        import asyncio
        from datetime import datetime, timezone
        from types import SimpleNamespace
        from organizer_control.runtime import TelegramRuntime
        photo, video = self.root / 'bridge-photo.jpg', self.root / 'bridge-video.mkv'
        photo.write_bytes(b'\xff\xd8\xff\xe0http-bridge-poster')
        video.write_bytes(b'http-bridge-video')
        channel = self.post('/channels', {'chat_id': -100987, 'organizer': 'emby',
                                         'authors': ['测试作者'], 'output_dir': str(self.output)}).get_json()['channel']
        chat = SimpleNamespace(id=-100987, title='隔离测试频道')
        shared = {'chat': chat, 'media_group_id': 'bridge', 'date': datetime.now(timezone.utc), 'empty': False}
        first = SimpleNamespace(id=12, caption=self.message['caption'],
                                photo=SimpleNamespace(file_name='photo.jpg', mime_type='image/jpeg', file_size=photo.stat().st_size),
                                video=None, **shared)
        second = SimpleNamespace(id=13, caption=None, photo=None,
                                 video=SimpleNamespace(file_name='video.mkv', mime_type='video/x-matroska', file_size=video.stat().st_size), **shared)
        class TelegramFixture:
            is_connected = True
            async def get_messages(inner, chat_id, message_ids):
                values = message_ids if isinstance(message_ids, list) else [message_ids]
                records = {12: first, 13: second}
                return [records[mid] for mid in values if mid in records]
            async def get_media_group(inner, chat_id, message_id):
                return [first, second]
        async def download(client, message, node):
            return {'status': 'success', 'path': str(photo if message.id == 12 else video)}
        runtime = TelegramRuntime(self.service, TelegramFixture(), legacy_download=download)
        self.service.runtime = runtime
        queued = self.post('/channels/' + channel['id'] + '/backfill', {'start_id': 12, 'end_id': 13, 'limit': 2})
        self.assertEqual(202, queued.status_code, queued.get_json())
        self.assertEqual('queued', queued.get_json()['job']['status'])
        async def process():
            for _ in range(4):
                if not await runtime.process_pending_once():
                    break
            await runtime.stop()
        asyncio.run(process())
        jobs = self.jobs.list()['jobs']
        self.assertEqual(2, len(jobs), jobs)
        self.assertTrue(all(j['status'] == 'completed' for j in jobs), jobs)
        archives = self.client.get('/api/organizer/archives').get_json()
        self.assertEqual(1, archives['total'], archives)
        image = self.client.get(archives['archives'][0]['poster_url'])
        self.assertEqual(photo.read_bytes(), image.data)
        image.close()


if __name__ == '__main__':
    unittest.main()
