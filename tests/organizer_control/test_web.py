"""HTTP tests use a deliberately isolated fake engine, never production responses."""
import ast
import copy
import json
import os
import tempfile
import unittest
from unittest import mock
from pathlib import Path

from organizer_control import ConfigStore, JobStore
from organizer_control.service import ManagementService
from module.organizer_web import create_app


class FakePlugins:
    def __init__(self, path):
        self.path = path
        self.data = json.loads(path.read_text()) if path.exists() else {}

    def save(self):
        self.path.write_text(json.dumps(self.data))

    def list(self):
        return [{k: v for k, v in p.items() if k not in ('code', 'history')} for p in self.data.values()]

    def get(self, plugin_id):
        return copy.deepcopy(self.data[plugin_id])

    def validate(self, code):
        try:
            ast.parse(code)
            return {'valid': True, 'errors': []}
        except SyntaxError:
            return {'valid': False, 'errors': ['syntax error']}

    def create(self, plugin_id, name, filename, code):
        if plugin_id in self.data:
            raise FileExistsError('plugin exists')
        self.data[plugin_id] = {'id': plugin_id, 'name': name, 'filename': filename, 'code': code,
                                'version': 1, 'history': [code]}
        self.save()
        return self.get(plugin_id)

    def update(self, plugin_id, code, name=None, filename=None, expected_version=None):
        plugin = self.data[plugin_id]
        if expected_version is not None and expected_version != plugin['version']:
            raise ValueError('version conflict')
        plugin.update(code=code, name=name or plugin['name'], filename=filename or plugin['filename'], version=plugin['version'] + 1)
        plugin['history'].append(code)
        self.save()
        return self.get(plugin_id)

    def rename(self, plugin_id, name, filename=None):
        plugin = self.data[plugin_id]
        return self.update(plugin_id, plugin['code'], name, filename)

    def rollback(self, plugin_id, version):
        return self.update(plugin_id, self.data[plugin_id]['history'][version - 1])


class FakeEngine:
    def __init__(self, state_dir):
        self.plugins = FakePlugins(Path(state_dir) / 'fake-plugins.json')

    def preview(self, plugin_id, message, options=None):
        plugin = self.plugins.get(plugin_id)
        return {'metadata': {'title': message['caption'].splitlines()[0], 'author': '测试作者', 'plot': ''},
                'items': [], 'plugin_id': plugin_id, 'plugin_version': plugin['version']}


class HTTPTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.config = ConfigStore(self.root / 'config.yaml')
        self.config.update_settings({'api_id': 123, 'api_hash': 'not-exposed', 'web_port': 5000})
        self.jobs = JobStore(self.root / 'jobs.sqlite3')
        self.engine = FakeEngine(self.root)
        self.service = ManagementService(self.config, self.engine, self.jobs, state_dir=self.root)
        self.app = create_app(self.service)
        self.app.config['TESTING'] = True
        self.client = self.app.test_client()
        self.csrf = self.status()['csrf_token']

    def status(self):
        return self.client.get('/api/organizer/status').get_json()

    def write(self, method, route, value, csrf=True):
        return self.client.open('/api/organizer' + route, method=method, json=value,
                                headers={'X-CSRF-Token': self.csrf} if csrf else {})

    def login(self):
        token = (self.root / 'bootstrap.token').read_text().strip()
        response = self.write('POST', '/auth/setup', {'setup_token': token, 'password': 'isolated-test-password'})
        self.assertEqual(200, response.status_code, response.get_json())
        self.csrf = self.status()['csrf_token']

    def plugin(self, plugin_id='test-rule'):
        response = self.write('POST', '/plugins', {'id': plugin_id, 'name': '测试规则', 'filename': 'rule.py', 'code': 'VALUE = 1\n'})
        self.assertEqual(201, response.status_code, response.get_json())
        return response.get_json()['plugin']

    def test_package_assets_load_after_authenticated_bootstrap_and_are_manifest_allowlisted(self):
        page = self.client.get('/')
        self.assertEqual(200, page.status_code)
        html = page.get_data(as_text=True)
        registry = html.index('archive-card-registry.js')
        app = html.index('/static/organizer/app.js')
        self.assertLess(registry, app)
        self.assertNotIn('plugins/emby', html)
        for path in ('/static/organizer/archive-card-registry.js', '/static/organizer/app.js'):
            response = self.client.get(path)
            self.assertEqual(200, response.status_code, path)
            self.assertNotIn(b'<html', response.data.lower())
        self.assertEqual(401, self.client.get('/api/organizer/plugin-packages').status_code)
        self.login()
        packages = self.client.get('/api/organizer/plugin-packages').get_json()['packages']
        emby = next(item for item in packages if item['id'] == 'emby')
        self.assertEqual(2, len(emby['assets']['scripts']))
        self.assertEqual(1, len(emby['assets']['styles']))
        for path in [*emby['assets']['scripts'], *emby['assets']['styles']]:
            response = self.client.get(path)
            self.assertEqual(200, response.status_code, path)
            self.assertIn(response.mimetype, ('text/javascript', 'text/css'))
            self.assertNotIn(b'<html', response.data.lower())
        for private in ('provider.py', 'defaults/options.json', 'schemas/options.py', 'schemas/archive.py'):
            response = self.client.get('/api/organizer/plugin-packages/emby/assets/' + private)
            self.assertEqual(404, response.status_code, private)
        anonymous = self.app.test_client()
        self.assertEqual(401, anonymous.get('/api/organizer/plugin-packages/emby/assets/editor/editor.js').status_code)

    def test_plugin_package_settings_roundtrip_revision_guard_and_auth(self):
        self.assertEqual(401, self.client.get('/api/organizer/plugin-packages/emby/settings').status_code)
        self.login()
        before = self.client.get('/api/organizer/plugin-packages/emby/settings').get_json()
        self.assertEqual('emby', before['plugin_id'])
        self.assertEqual({'rating': ''}, before['options'])
        saved = self.write('PUT', '/plugin-packages/emby/settings', {
            'options': {'rating': 'TV-PG'}, 'revision': before['revision']})
        self.assertEqual(200, saved.status_code, saved.get_json())
        self.assertEqual({'rating': 'TV-PG'}, saved.get_json()['options'])
        readback = self.client.get('/api/organizer/plugin-packages/emby/settings').get_json()
        self.assertEqual(saved.get_json(), readback)
        conflict = self.write('PUT', '/plugin-packages/emby/settings', {
            'options': {'rating': 'G'}, 'revision': before['revision']})
        self.assertEqual(409, conflict.status_code)
        self.assertEqual(400, self.write('PUT', '/plugin-packages/emby/settings', {'options': []}).status_code)

    def test_generic_archive_action_and_delete_dispatch_by_stable_id(self):
        self.login()
        archive_id = 'arc_' + 'a' * 64
        entry = {'archive_id': archive_id, 'plugin_data': {'schema_version': 1}}
        with mock.patch.object(self.service, 'archive_action', return_value={'archive': entry, 'archive_entry': entry}) as action:
            response = self.write('POST', f'/archive-items/{archive_id}/actions/refresh_reactions', {})
            self.assertEqual(200, response.status_code, response.get_json())
            action.assert_called_once_with(archive_id, 'refresh_reactions', {})
        with mock.patch.object(self.service, 'delete_archive_item', return_value={'deleted': True, 'archive_id': archive_id}) as delete:
            response = self.write('DELETE', f'/archive-items/{archive_id}', {'delete_files': True, 'expected_revision': 'a' * 64})
            self.assertEqual(200, response.status_code, response.get_json())
            delete.assert_called_once_with(archive_id, {'delete_files': True, 'expected_revision': 'a' * 64})
        anonymous = self.app.test_client()
        self.assertEqual(401, anonymous.post(f'/api/organizer/archive-items/{archive_id}/actions/refresh_reactions', json={}).status_code)
        self.assertEqual(403, self.client.post(f'/api/organizer/archive-items/{archive_id}/actions/refresh_reactions', json={}).status_code)
        self.assertEqual(403, self.client.post(f'/api/organizer/archive-items/{archive_id}/actions/refresh_reactions', json={}, headers={'X-CSRF-Token': 'wrong'}).status_code)

    def test_jobs_message_grouping_happens_before_pagination_and_flat_contract_stays(self):
        # Two attempts for one message must remain together, including a failed
        # older attempt; pagination applies to groups, not individual rows.
        for idx, status in enumerate(('failed', 'completed')):
            row = self.jobs.enqueue(
                'telegram_message', 'channel',
                {'message': {'chat_id': -100123, 'message_id': 42, 'media': []}},
                source={'chat_id': -100123, 'message_id': 42}, dedupe_key='attempt-' + str(idx))
            self.jobs.update(row['id'], status=status, error='synthetic failure' if status == 'failed' else None)
        for message_id in (43, 44):
            self.jobs.enqueue('telegram_message', 'channel',
                              {'message': {'chat_id': -100123, 'message_id': message_id, 'media': []}},
                              source={'chat_id': -100123, 'message_id': message_id})

        self.login()
        flat = self.client.get('/api/organizer/jobs').get_json()
        self.assertEqual(4, flat['total'])
        grouped = self.client.get('/api/organizer/jobs?group_by=message&limit=1&offset=2').get_json()
        self.assertEqual('message', grouped['group_by'])
        self.assertEqual(3, grouped['total'])
        self.assertEqual(1, len(grouped['jobs']))
        self.assertEqual(2, len(grouped['jobs'][0]['jobs']))
        self.assertEqual({'failed': 1, 'completed': 1}, grouped['jobs'][0]['status_counts'])
        failed = self.client.get('/api/organizer/jobs?group_by=message&status=failed').get_json()
        self.assertEqual(1, failed['total'])
        self.assertEqual(2, len(failed['jobs'][0]['jobs']))
        self.assertEqual(400, self.client.get('/api/organizer/jobs?group_by=wrong').status_code)

    def test_archive_delete_route_requires_json_csrf_and_returns_service_receipt(self):
        self.login()
        with mock.patch.object(self.service, 'delete_archive', return_value={
                'deleted': True, 'already_deleted': False, 'job_id': 'job-x', 'index': 2}) as delete:
            response = self.write('DELETE', '/archives/job-x/2', {
                'delete_files': True, 'expected_revision': 'a' * 64})
            self.assertEqual(200, response.status_code, response.get_json())
            self.assertEqual({'deleted': True, 'already_deleted': False, 'job_id': 'job-x', 'index': 2}, response.get_json())
            delete.assert_called_once_with('job-x', 2, {'delete_files': True, 'expected_revision': 'a' * 64})
        rejected = self.client.delete('/api/organizer/archives/job-x/2',
                                      json={'delete_files': True, 'expected_revision': 'a' * 64})
        self.assertEqual(403, rejected.status_code)

    def test_archive_reaction_refresh_route_requires_auth_and_csrf(self):
        self.assertEqual(401, self.client.post('/api/organizer/archives/job-x/2/reactions', json={}).status_code)
        self.login()
        with mock.patch.object(self.service, 'refresh_archive_reactions', return_value={
                'job_id': 'job-x', 'index': 2, 'source_chat_title': '频道',
                'source_message_url': 'https://t.me/source/123',
                'reaction_counts': [{'emoji': '👍', 'count': 3}],
                'reaction_counts_checked_at': '2026-12-02T05:01:00+00:00'}) as refresh:
            rejected = self.client.post('/api/organizer/archives/job-x/2/reactions', json={})
            self.assertEqual(403, rejected.status_code)
            response = self.write('POST', '/archives/job-x/2/reactions', {})
            self.assertEqual(200, response.status_code, response.get_json())
            self.assertEqual('频道', response.get_json()['source_chat_title'])
            refresh.assert_called_once_with('job-x', 2)

    def test_status_private_bootstrap_and_offline(self):
        status = self.status()
        self.assertFalse(status['authenticated'])
        self.assertTrue(status['setup_required'])
        self.assertNotIn('bootstrap', json.dumps(status))
        self.assertNotIn('not-exposed', json.dumps(status))
        token_path = self.root / 'bootstrap.token'
        self.assertEqual(0o600, token_path.stat().st_mode & 0o777)
        self.login()
        status = self.status()
        self.assertFalse(status['runtime']['connected'])
        self.assertEqual('offline', status['runtime']['mode'])
        self.assertEqual(0, status['stats']['active'])

    def test_unauthenticated_cannot_edit_or_execute(self):
        for method, path in [('GET', '/settings'), ('GET', '/plugins'), ('PUT', '/plugins/emby'),
                             ('POST', '/plugins/validate'), ('POST', '/plugins/emby/preview'), ('GET', '/archives')]:
            result = self.client.open('/api/organizer' + path, method=method, json={'code': 'x=1'})
            self.assertEqual(401, result.status_code, (path, result.get_json()))

    def test_setup_requires_private_token_and_csrf(self):
        self.assertEqual(403, self.write('POST', '/auth/setup', {'setup_token': 'wrong', 'password': 'long-enough-test-password'}).status_code)
        token = (self.root / 'bootstrap.token').read_text().strip()
        self.assertEqual(403, self.write('POST', '/auth/setup', {'setup_token': token, 'password': 'long-enough-test-password'}, False).status_code)
        self.login()
        self.assertFalse((self.root / 'bootstrap.token').exists())
        self.assertEqual(409, self.write('POST', '/auth/setup', {'setup_token': token, 'password': 'second-test-password'}).status_code)

    def test_session_secret_persists_cookie_policy(self):
        self.login()
        before = self.app.secret_key
        other = create_app(ManagementService(self.config, self.engine, self.jobs, state_dir=self.root))
        self.assertEqual(before, other.secret_key)
        self.assertNotEqual('tdl', before)
        self.assertTrue(self.app.config['SESSION_COOKIE_HTTPONLY'])
        self.assertEqual('Strict', self.app.config['SESSION_COOKIE_SAMESITE'])
        self.assertEqual(0o600, (self.root / 'session.secret').stat().st_mode & 0o777)

    def test_login_logout_and_wrong_password(self):
        self.login()
        self.assertEqual(200, self.write('POST', '/auth/logout', {}).status_code)
        self.csrf = self.status()['csrf_token']
        self.assertFalse(self.status()['authenticated'])
        self.assertEqual(401, self.write('POST', '/auth/login', {'password': 'wrong'}).status_code)
        self.assertEqual(200, self.write('POST', '/auth/login', {'password': 'isolated-test-password'}).status_code)
        self.assertTrue(self.status()['authenticated'])
        self.assertNotIn('isolated-test-password', (self.root / 'auth.json').read_text())

    def test_existing_web_login_secret_no_takeover(self):
        self.config.update_settings({'web_login_secret': 'legacy-private-password'})
        self.assertFalse(self.status()['setup_required'])
        response = self.write('POST', '/auth/login', {'password': 'legacy-private-password'})
        self.assertEqual(200, response.status_code)
        self.assertTrue(self.status()['authenticated'])

    def test_json_csrf_and_error_envelope(self):
        self.login()
        self.assertEqual(403, self.write('PUT', '/settings', {'web_port': 5001}, False).status_code)
        result = self.client.put('/api/organizer/settings', data='{}', headers={'X-CSRF-Token': self.csrf})
        self.assertEqual(415, result.status_code)
        result = self.write('PUT', '/settings', [])
        self.assertEqual(400, result.status_code)
        self.assertIn('error', result.get_json())
        unknown = self.client.get('/api/organizer/not-a-route')
        self.assertEqual(404, unknown.status_code)
        self.assertIn('error', unknown.get_json())

    def test_settings_roundtrip_and_revision(self):
        self.login()
        before = self.client.get('/api/organizer/settings').get_json()
        self.assertEqual('********', before['settings']['api_hash'])
        response = self.write('PUT', '/settings', {'settings': {'web_port': 5011, 'extension': {'keep': 1}}, 'revision': before['revision']})
        self.assertEqual(200, response.status_code)
        self.assertIn('web_port', response.get_json()['restart_required'])
        self.assertEqual(5011, self.config.read()['web_port'])
        self.assertEqual(409, self.write('PUT', '/settings', {'web_port': 5012, 'revision': before['revision']}).status_code)
        self.assertEqual(400, self.write('PUT', '/settings', {'web_port': 'bad'}).status_code)

    def test_api_id_http_roundtrip_uses_integer_and_retains_secret_masks(self):
        self.login()
        before = self.client.get('/api/organizer/settings').get_json()
        response = self.write('PUT', '/settings', {
            'settings': {'api_id': '67890', 'api_hash': ''}, 'revision': before['revision']})
        self.assertEqual(200, response.status_code, response.get_json())
        settings = self.client.get('/api/organizer/settings').get_json()['settings']
        self.assertIs(type(settings['api_id']), int)
        self.assertEqual(67890, settings['api_id'])
        self.assertIs(type(ConfigStore(self.root / 'config.yaml').read()['api_id']), int)
        self.assertEqual('********', settings['api_hash'])
        self.assertNotIn('not-exposed', response.get_data(as_text=True))
        before_bytes = self.config.path.read_bytes()
        for value in (True, 67890.0, 1.5, '²', '１２３', '9' * 5000):
            with self.subTest(value=str(value)[:40]):
                response = self.write('PUT', '/settings', {'api_id': value})
                self.assertEqual(400, response.status_code, response.get_json())
                self.assertIn('error', response.get_json())
                self.assertEqual(before_bytes, self.config.path.read_bytes())

    def test_channels_crud_is_persistent_no_auto_scan(self):
        self.login()
        response = self.write('POST', '/channels', {'chat_id': 'https://t.me/c/98765/12', 'listen': True})
        self.assertEqual(201, response.status_code)
        channel = response.get_json()['channel']
        self.assertEqual('', channel['organizer'])
        self.assertEqual(0, self.jobs.list()['total'])
        response = self.write('PUT', '/channels/' + channel['id'], {'title': '新名称', 'enabled': False})
        self.assertEqual(200, response.status_code)
        self.assertFalse(self.config.channels()[0]['enabled'])
        response = self.write('DELETE', '/channels/' + channel['id'], {})
        self.assertEqual(200, response.status_code)
        self.assertEqual([], ConfigStore(self.root / 'config.yaml').channels())

    def test_channel_rejects_unknown_plugin(self):
        self.login()
        result = self.write('POST', '/channels', {'chat_id': '@example_channel', 'organizer': 'missing'})
        self.assertEqual(400, result.status_code)
        self.assertEqual([], self.config.channels())

    def test_backfill_is_pinned_bounded_and_waiting_offline(self):
        self.login()
        self.plugin()
        channel = self.write('POST', '/channels', {'chat_id': '@example_channel', 'organizer': 'test-rule', 'authors': ['甲']}).get_json()['channel']
        response = self.write('POST', '/channels/' + channel['id'] + '/backfill', {'start_id': 10, 'end_id': 20, 'limit': 10})
        self.assertEqual(202, response.status_code, response.get_json())
        job = response.get_json()['job']
        saved = JobStore(self.root / 'jobs.sqlite3').get(job['id'])
        self.assertEqual('queued', saved['status'])
        self.assertEqual('waiting_connection', saved['step'])
        self.assertEqual(1, saved['plugin_version'])
        self.assertEqual(['甲'], saved['snapshot']['authors'])
        self.assertEqual(400, self.write('POST', '/channels/' + channel['id'] + '/backfill', {'start_id': 30, 'end_id': 20}).status_code)
        self.assertEqual(400, self.write('POST', '/channels/' + channel['id'] + '/backfill', {'limit': 10001}).status_code)
        self.assertEqual(400, self.write('POST', '/channels/' + channel['id'] + '/backfill', {'date_start': 'not-a-date'}).status_code)

    def test_backfill_requires_a_valid_boundary_before_enqueue_or_wake(self):
        from unittest.mock import Mock
        self.login()
        channel = self.write('POST', '/channels', {'chat_id': '@range_channel'}).get_json()['channel']
        self.service._wake = Mock()
        specs = ({}, {'limit': 10}, {'start_id': None}, {'end_id': None, 'limit': 10},
                 {'start_id': 0}, {'end_id': 0}, {'start_id': 0, 'end_id': 5},
                 {'date_start': '2026-01-01', 'end_id': 0},
                 {'date_start': '', 'date_end': None},
                 {'start_id': None, 'end_id': None, 'date_start': '', 'date_end': '', 'limit': 10},
                 {'start_id': False}, {'end_id': 1.5}, {'start_id': '10'}, {'end_id': -1},
                 {'date_start': '2026-02-30'}, {'date_end': 'not-a-date'},
                 {'start_id': 1, 'date_end': 'not-a-date'},
                 {'start_id': 1, 'end_id': 0}, {'start_id': 1, 'limit': 10001},
                 {'start_id': 1, 'limit': 0}, {'start_id': 1, 'limit': True},
                 {'start_id': 1, 'limit': None}, {'start_id': 1, 'limit': 1.5})
        for spec in specs:
            with self.subTest(spec=spec):
                response = self.write('POST', '/channels/' + channel['id'] + '/backfill', spec)
                self.assertEqual(400, response.status_code, response.get_json())
                self.assertIn('error', response.get_json())
                self.assertEqual(0, JobStore(self.root / 'jobs.sqlite3').list()['total'])
                self.service._wake.assert_not_called()

    def test_backfill_accepts_each_single_valid_boundary_and_bounded_limit(self):
        self.login()
        channel = self.write('POST', '/channels', {'chat_id': '@single_range'}).get_json()['channel']
        specs = ({'start_id': 1}, {'end_id': 20}, {'date_start': '2026-01-01'},
                 {'date_end': '2026-01-02T12:34:56+08:00'}, {'start_id': 1, 'limit': 10000})
        for index, spec in enumerate(specs, 1):
            with self.subTest(spec=spec):
                response = self.write('POST', '/channels/' + channel['id'] + '/backfill', spec)
                self.assertEqual(202, response.status_code, response.get_json())
                row = JobStore(self.root / 'jobs.sqlite3').get(response.get_json()['job']['id'])
                self.assertEqual('queued', row['status'])
                self.assertEqual('waiting_connection', row['step'])
                self.assertEqual(spec.get('limit', 1000), row['payload']['limit'])
                for key, value in spec.items():
                    self.assertEqual(value, row['payload'][key])
                self.assertEqual(index, self.jobs.list()['total'])

    def test_backfill_compares_full_timestamps_with_timezone_and_naive_utc(self):
        self.login()
        channel = self.write('POST', '/channels', {'chat_id': '@date_range'}).get_json()['channel']
        invalid = (
            ('2026-01-01T20:00:00Z', '2026-01-01T10:00:00Z'),
            ('2026-01-01T00:00:00-12:00', '2026-01-02T00:00:00+14:00'),
            ('2026-01-01T00:00:00.000002Z', '2026-01-01T00:00:00.000001Z'),
            ('2026-01-01T12:00:00', '2026-01-01T19:00:00+08:00'))
        for start, end in invalid:
            with self.subTest(start=start, end=end):
                response = self.write('POST', '/channels/' + channel['id'] + '/backfill',
                                      {'date_start': start, 'date_end': end})
                self.assertEqual(400, response.status_code, response.get_json())
                self.assertEqual(0, self.jobs.list()['total'])
        valid = (
            ('2026-01-02T00:00:00+14:00', '2026-01-01T23:00:00-12:00'),
            ('2026-01-01T12:00:00+08:00', '2026-01-01T04:00:00Z'),
            ('2026-01-01T12:00:00', '2026-01-01T12:00:00Z'))
        for start, end in valid:
            with self.subTest(start=start, end=end):
                response = self.write('POST', '/channels/' + channel['id'] + '/backfill',
                                      {'date_start': start, 'date_end': end})
                self.assertEqual(202, response.status_code, response.get_json())

    def test_plugin_crud_rename_validate_preview_rollback(self):
        self.login()
        plugin = self.plugin()
        self.assertNotIn('code', self.client.get('/api/organizer/plugins').get_json()['plugins'][0])
        result = self.write('PUT', '/plugins/test-rule', {'code': 'VALUE=2\n', 'expected_version': 1})
        self.assertEqual(2, result.get_json()['plugin']['version'])
        self.assertEqual(409, self.write('PUT', '/plugins/test-rule', {'code': 'VALUE=3', 'expected_version': 1}).status_code)
        renamed = self.write('POST', '/plugins/test-rule/rename', {'name': '新规则', 'filename': 'new_rule.py'})
        self.assertEqual('test-rule', renamed.get_json()['plugin']['id'])
        self.assertEqual('new_rule.py', self.engine.plugins.get('test-rule')['filename'])
        validation = self.write('POST', '/plugins/validate', {'code': 'broken('})
        self.assertFalse(validation.get_json()['valid'])
        preview = self.write('POST', '/plugins/test-rule/preview', {'caption': '测试标题\n社区作者： #测试作者', 'media': []})
        self.assertEqual('测试标题', preview.get_json()['metadata']['title'])
        rollback = self.write('POST', '/plugins/test-rule/rollback', {'version': 1})
        self.assertEqual('VALUE = 1\n', rollback.get_json()['plugin']['code'])
        self.assertEqual(plugin['id'], rollback.get_json()['plugin']['id'])

    def test_plugin_invalid_filename_code_and_unsaved_preview(self):
        self.login()
        self.assertEqual(400, self.write('POST', '/plugins', {'id': '../bad', 'name': 'x', 'filename': '../../x.py', 'code': 'x=1'}).status_code)
        self.plugin()
        self.assertEqual(400, self.write('PUT', '/plugins/test-rule', {'code': 'broken('}).status_code)
        self.assertEqual(400, self.write('POST', '/plugins/test-rule/preview', {'caption': 'x', 'code': 'x=1'}).status_code)

    def test_plugin_delete_is_durable_and_protects_references(self):
        self.login()
        self.plugin()
        channel = self.write('POST', '/channels', {'chat_id': '@example_channel', 'organizer': 'test-rule'}).get_json()['channel']
        self.assertEqual(409, self.write('DELETE', '/plugins/test-rule', {}).status_code)
        self.write('PUT', '/channels/' + channel['id'], {'organizer': ''})
        self.assertEqual(200, self.write('DELETE', '/plugins/test-rule', {}).status_code)
        self.assertEqual([], self.client.get('/api/organizer/plugins').get_json()['plugins'])
        self.assertEqual(404, self.client.get('/api/organizer/plugins/test-rule').status_code)

    def test_jobs_retry_list_stats_and_events_sanitized(self):
        self.login()
        job = self.jobs.enqueue('backfill', payload={'limit': 10})
        self.jobs.update(job['id'], status='failed', error='api_hash=not-exposed password=do-not-show')
        result = self.write('POST', '/jobs/' + job['id'] + '/retry', {})
        self.assertEqual(202, result.status_code)
        self.assertEqual('queued', self.jobs.get(job['id'])['status'])
        self.assertEqual(409, self.write('POST', '/jobs/' + job['id'] + '/retry', {}).status_code)
        result = self.client.get('/api/organizer/jobs?status=queued&limit=1&offset=0').get_json()
        self.assertEqual(1, result['total'])
        self.assertEqual(400, self.client.get('/api/organizer/jobs?limit=bad').status_code)
        text = self.client.get('/api/organizer/events').get_data(as_text=True)
        self.assertNotIn('not-exposed', text)
        self.assertNotIn('do-not-show', text)

    def test_offline_downloads_and_durable_desired_state(self):
        self.login()
        result = self.client.get('/api/organizer/downloads').get_json()
        self.assertEqual([], result['downloads'])
        self.assertEqual(0, result['download_speed'])
        self.assertFalse(result['runtime']['connected'])
        result = self.write('POST', '/downloads/state', {'state': 'pause'})
        self.assertEqual(200, result.status_code)
        self.assertFalse(result.get_json()['applied'])
        self.assertEqual('pause', self.jobs.get_state('download_state'))
        self.assertEqual(400, self.write('POST', '/downloads/state', {'state': 'go'}).status_code)

    def test_runtime_injection_reports_real_progress(self):
        class Runtime:
            state = 'continue'
            def status(inner):
                return {'connected': True, 'mode': 'telegram', 'listening': True}
            def downloads(inner):
                return {'downloads': [{'id': 'real-progress', 'progress': 25}], 'download_speed': 12, 'download_state': inner.state}
            def set_download_state(inner, state):
                inner.state = state
                return state
        self.service.runtime = Runtime()
        self.login()
        self.assertTrue(self.status()['runtime']['connected'])
        result = self.client.get('/api/organizer/downloads').get_json()
        self.assertEqual('real-progress', result['downloads'][0]['id'])
        self.assertTrue(self.write('POST', '/downloads/state', {'state': 'pause'}).get_json()['applied'])
        self.assertEqual('pause', self.service.runtime.state)

    def test_archives_empty_and_no_arbitrary_file_read(self):
        self.login()
        empty = {'archives': [], 'total': 0, 'unfiltered_total': 0, 'offset': 0,
                 'query': {'q': '', 'search_field': 'all', 'sort': 'archived_at',
                           'direction': 'desc', 'source_types': [], 'source_ids': [],
                           'plugin_ids': [], 'rule_ids': [], 'plugin_filters': {}}}
        self.assertEqual(empty, self.client.get('/api/organizer/archives').get_json())
        self.assertEqual(404, self.client.get('/api/organizer/archives/missing/0/poster?path=/etc/passwd').status_code)
        outside = self.root / 'secret.jpg'
        outside.write_bytes(b'\xff\xd8\xffsecret-file')
        output = self.root / 'output'
        output.mkdir()
        job = self.jobs.enqueue('organize', snapshot={'output_dir': str(output)})
        self.jobs.update(job['id'], status='completed', result={'items': [{'title': 'x', 'directory': str(output), 'poster': str(outside)}]})
        self.assertEqual(404, self.client.get('/api/organizer/archives/' + job['id'] + '/0/poster').status_code)

    def test_manifest_backed_poster_and_symlink_rejection(self):
        self.login()
        output = self.root / 'output'
        directory = output / '作者' / '作品'
        directory.mkdir(parents=True)
        poster = directory / 'poster.jpg'
        poster.write_bytes(b'\xff\xd8\xff\xe0image-data')
        item = {'title': '作品', 'author': '作者', 'plot': '剧情', 'directory': str(directory), 'poster': str(poster)}
        (directory / 'manifest.json').write_text(json.dumps({'items': [item]}))
        job = self.jobs.enqueue('organize', snapshot={'output_dir': str(output)})
        self.jobs.update(job['id'], status='completed', result={'items': [item]})
        listing = self.client.get('/api/organizer/archives').get_json()
        self.assertEqual(1, listing['total'])
        response = self.client.get(listing['archives'][0]['poster_url'])
        self.assertEqual(200, response.status_code)
        self.assertTrue(response.content_type.startswith('image/'))
        response.close()
        poster.unlink()
        outside = self.root / 'outside.jpg'
        outside.write_bytes(b'\xff\xd8\xffprivate')
        poster.symlink_to(outside)
        self.assertEqual(404, self.client.get('/api/organizer/archives/' + job['id'] + '/0/poster').status_code)


    def test_malformed_backfill_is_validation_not_server_error(self):
        self.login()
        channel = self.write('POST', '/channels', {'chat_id': '@validation_channel'}).get_json()['channel']
        for spec in ({'limit': None}, {'limit': True}, {'start_id': 2**80}, {'date_start': False},
                     {'date_end': []}, {'unknown': 1}, {'date_start': '2026-02-01', 'date_end': '2026-01-01'}):
            with self.subTest(spec=spec):
                response = self.write('POST', '/channels/' + channel['id'] + '/backfill', spec)
                self.assertEqual(400, response.status_code, response.get_json())
        self.assertEqual(0, self.jobs.list()['total'])

    def test_broken_json_and_external_yaml_errors_stay_json(self):
        self.login()
        response = self.client.put('/api/organizer/settings', data='{broken',
                                   content_type='application/json', headers={'X-CSRF-Token': self.csrf})
        self.assertEqual(400, response.status_code)
        self.assertIn('error', response.get_json())
        self.config.path.write_text('proxy: [broken yaml\n')
        response = self.client.get('/api/organizer/settings')
        self.assertEqual(400, response.status_code)
        self.assertIn('error', response.get_json())
        self.assertNotIn('not-exposed', response.get_data(as_text=True))

    def test_credential_rotation_retains_editor_invalidates_other_sessions(self):
        self.login()
        other = self.app.test_client()
        token = other.get('/api/organizer/status').get_json()['csrf_token']
        response = other.post('/api/organizer/auth/login', json={'password': 'isolated-test-password'},
                              headers={'X-CSRF-Token': token})
        self.assertEqual(200, response.status_code)
        response = self.write('PUT', '/settings', {'web_login_secret': 'rotated-test-only-password'})
        self.assertEqual(200, response.status_code)
        self.assertEqual(200, self.client.get('/api/organizer/settings').status_code)
        self.assertEqual(401, other.get('/api/organizer/settings').status_code)

    def test_short_setup_password_rejected(self):
        token = (self.root / 'bootstrap.token').read_text().strip()
        self.assertEqual(400, self.write('POST', '/auth/setup', {'setup_token': token, 'password': 'short'}).status_code)
        self.assertTrue((self.root / 'bootstrap.token').exists())

    def test_proxy_origin_setup_allowed_with_private_token_and_csrf(self):
        token = (self.root / 'bootstrap.token').read_text().strip()
        response = self.client.post('/api/organizer/auth/setup',
                                    json={'setup_token': token, 'password': 'isolated-test-password'},
                                    headers={'X-CSRF-Token': self.csrf,
                                             'Origin': 'https://organizer.example.invalid:9443'})
        self.assertEqual(200, response.status_code, response.get_json())
        self.assertTrue(response.get_json()['authenticated'])
        self.assertFalse((self.root / 'bootstrap.token').exists())

    def test_proxy_origin_login_and_authenticated_writes_allowed(self):
        self.login()
        for index, origin in enumerate(('http://localhost', 'https://localhost',
                                        'https://organizer.example.invalid:9443')):
            with self.subTest(origin=origin):
                headers = {'X-CSRF-Token': self.csrf, 'Origin': origin}
                response = self.client.post('/api/organizer/auth/logout', json={}, headers=headers)
                self.assertEqual(200, response.status_code, response.get_json())
                headers['X-CSRF-Token'] = response.get_json()['csrf_token']
                response = self.client.post('/api/organizer/auth/login',
                                            json={'password': 'isolated-test-password'}, headers=headers)
                self.assertEqual(200, response.status_code, response.get_json())
                self.assertTrue(response.get_json()['authenticated'])
                self.csrf = response.get_json()['csrf_token']
                headers['X-CSRF-Token'] = self.csrf
                response = self.client.put('/api/organizer/settings',
                                           json={'web_port': 5011 + index}, headers=headers)
                self.assertEqual(200, response.status_code, response.get_json())
                self.assertEqual(5011 + index, self.config.read()['web_port'])

    def test_proxy_origin_still_requires_authentication_csrf_and_json(self):
        self.login()
        origin = {'Origin': 'https://organizer.example.invalid:9443'}
        for token in (None, 'invalid-test-csrf'):
            with self.subTest(token_present=token is not None):
                headers = dict(origin)
                if token is not None:
                    headers['X-CSRF-Token'] = token
                response = self.client.put('/api/organizer/settings',
                                           json={'web_port': 5011}, headers=headers)
                self.assertEqual(403, response.status_code, response.get_json())
                self.assertIn('CSRF', response.get_json()['error'])
        headers = dict(origin, **{'X-CSRF-Token': self.csrf})
        response = self.client.put('/api/organizer/settings', data='{}', headers=headers)
        self.assertEqual(415, response.status_code)
        self.assertEqual(5000, self.config.read()['web_port'])
        other = self.app.test_client()
        token = other.get('/api/organizer/status').get_json()['csrf_token']
        response = other.put('/api/organizer/settings', json={'web_port': 5011},
                             headers=dict(origin, **{'X-CSRF-Token': token}))
        self.assertEqual(401, response.status_code)
        response = other.post('/api/organizer/auth/login', json={'password': 'invalid-test-password'},
                              headers=dict(origin, **{'X-CSRF-Token': token}))
        self.assertEqual(401, response.status_code, response.get_json())
        self.assertFalse(other.get('/api/organizer/status').get_json()['authenticated'])

    def test_rate_limited_login_failures_do_not_expose_passwords(self):
        self.login()
        self.write('POST', '/auth/logout', {})
        self.csrf = self.status()['csrf_token']
        for _ in range(10):
            self.assertEqual(401, self.write('POST', '/auth/login', {'password': 'invalid-test-password'}).status_code)
        self.assertEqual(429, self.write('POST', '/auth/login', {'password': 'invalid-test-password'}).status_code)
        self.assertNotIn('invalid-test-password', json.dumps(self.jobs.events()))


if __name__ == '__main__':
    unittest.main()
