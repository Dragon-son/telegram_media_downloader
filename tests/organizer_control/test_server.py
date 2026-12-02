"""Exercise the real standalone HTTP process in an ephemeral offline directory."""
import http.cookiejar
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

import organizer_server


class ServerTests(unittest.TestCase):
    def test_fixed_cli_and_environment(self):
        parsed = organizer_server.parser().parse_args(['--config', '/data/config.yaml', '--state-dir', '/data/state',
                                                     '--host', '0.0.0.0', '--port', '5000', '--offline'])
        self.assertEqual('/data/config.yaml', parsed.config)
        self.assertEqual('/data/state', parsed.state_dir)
        self.assertTrue(parsed.offline)
        self.assertEqual(5000, parsed.port)
        with mock.patch.dict(os.environ, {'ORGANIZER_CONFIG': '/private/dev.yaml', 'ORGANIZER_STATE_DIR': '/private/state', 'ORGANIZER_PORT': '5111'}):
            parsed = organizer_server.parser().parse_args([])
            self.assertEqual('/private/dev.yaml', parsed.config)
            self.assertEqual('/private/state', parsed.state_dir)
            self.assertEqual(5111, parsed.port)

    def test_import_never_loads_telegram_client_or_legacy_app(self):
        process = subprocess.run([sys.executable, '-c',
                                  'import sys; import organizer_server; '
                                  'assert "pyrogram" not in sys.modules; '
                                  'assert "module.app" not in sys.modules; '
                                  'assert "module.web" not in sys.modules'], capture_output=True, text=True, timeout=20)
        self.assertEqual(0, process.returncode, process.stderr)

    def test_actual_offline_server_setup_cookie_settings_and_queue(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            state, config = root / 'state', root / 'dev.yaml'
            config.write_text('api_id: 123\napi_hash: isolated-hash\nchat: []\n')
            with socket.socket() as sock:
                sock.bind(('127.0.0.1', 0))
                port = sock.getsockname()[1]
            process = subprocess.Popen([sys.executable, 'organizer_server.py', '--config', str(config),
                                        '--state-dir', str(state), '--host', '127.0.0.1', '--port', str(port), '--offline'],
                                       stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            client = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
            base = 'http://127.0.0.1:' + str(port)
            def request(path, data=None, csrf=None, method=None):
                headers = {'Content-Type': 'application/json'} if data is not None else {}
                if csrf:
                    headers['X-CSRF-Token'] = csrf
                message = urllib.request.Request(base + '/api/organizer' + path,
                                                  data=json.dumps(data).encode() if data is not None else None,
                                                  headers=headers, method=method)
                with client.open(message, timeout=3) as response:
                    return json.load(response)
            output = ''
            try:
                deadline = time.monotonic() + 20
                while True:
                    try:
                        status = request('/status')
                        break
                    except OSError:
                        if process.poll() is not None or time.monotonic() > deadline:
                            self.fail('独立离线服务未成功启动')
                        time.sleep(0.1)
                token = (state / 'bootstrap.token').read_text().strip()
                self.assertNotIn(token, json.dumps(status))
                setup = request('/auth/setup', {'setup_token': token, 'password': 'test-only-admin-password'}, status['csrf_token'])
                self.assertTrue(setup['authenticated'])
                status = request('/status')
                self.assertFalse(status['runtime']['connected'])
                self.assertEqual('offline', status['runtime']['mode'])
                self.assertEqual('********', request('/settings')['settings']['api_hash'])
                channel = request('/channels', {'chat_id': '@offline_channel'}, status['csrf_token'])['channel']
                backfill_path = '/channels/' + channel['id'] + '/backfill'
                for invalid in ({}, {'limit': 5}):
                    with self.subTest(invalid=invalid):
                        with self.assertRaises(urllib.error.HTTPError) as rejected:
                            request(backfill_path, invalid, status['csrf_token'])
                        self.assertEqual(400, rejected.exception.code)
                        self.assertIn('error', json.load(rejected.exception))
                        rejected.exception.close()
                self.assertEqual(0, request('/jobs')['total'])
                job = request(backfill_path, {'start_id': 1, 'end_id': 5, 'limit': 5}, status['csrf_token'])['job']
                self.assertEqual('queued', job['status'])
                self.assertEqual('waiting_connection', job['step'])
                self.assertEqual(1, request('/jobs')['total'])
                with client.open(base + '/', timeout=3) as response:
                    self.assertEqual(200, response.status)
                    self.assertIn('媒体工作台', response.read().decode())
                self.assertFalse((state / 'sessions').exists())
            finally:
                process.terminate()
                try:
                    output, _ = process.communicate(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()
                    output, _ = process.communicate(timeout=5)
            self.assertNotIn('test-only-admin-password', output)
            self.assertNotIn(token, output)


if __name__ == '__main__':
    unittest.main()
