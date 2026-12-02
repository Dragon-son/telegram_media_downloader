#!/usr/bin/env python3
"""Exercise real HTTP + launcher + exec in a disposable, network-none container.

Only the Telegram transport is injected. The config, session lock, application
startup/shutdown, management API and execv are real. Never mounts production
state or authenticates a Telegram account. Requires a local test image with the
application dependencies; defaults to telegram-media-organizer:test.
"""
import argparse
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import uuid

ROOT = Path(__file__).resolve().parents[1]

LAUNCHER = r'''
import json
import os
from pathlib import Path
from types import SimpleNamespace
import media_downloader as downloader
import organizer_entrypoint
from organizer_control.runtime import TelegramRuntime

class FixtureTelegramClient:
    def __init__(self, *args, **kwargs):
        self.is_connected = False
        self.max_concurrent_transmissions = 1
    async def start(self):
        self.is_connected = True
    async def stop(self):
        self.is_connected = False
    async def get_me(self):
        return SimpleNamespace(id=700)

downloader.HookClient = FixtureTelegramClient
downloader.app.log_file_path = '/state/log'
original_start = TelegramRuntime.start
async def record_start(self):
    result = await original_start(self)
    with Path('/state/boots.jsonl').open('a') as handle:
        handle.write(json.dumps({'pid': os.getpid(),
            'max_download_task': downloader.app.max_download_task,
            'workers': len(self._worker_tasks)}) + '\n')
    return result
TelegramRuntime.start = record_start
raise SystemExit(organizer_entrypoint.main())
'''

PROBE = r'''
import http.cookiejar
import json
from pathlib import Path
import time
import urllib.request
jar = http.cookiejar.CookieJar()
opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
csrf = None
def request(route, method='GET', body=None):
    headers = {'Content-Type': 'application/json'}
    if csrf:
        headers['X-CSRF-Token'] = csrf
    data = None if body is None else json.dumps(body).encode()
    query = urllib.request.Request('http://127.0.0.1:5000/api/organizer' + route,
        data=data, method=method, headers=headers)
    with opener.open(query, timeout=3) as response:
        return response.status, json.load(response)

deadline = time.monotonic() + 40
while True:
    try:
        _, status = request('/status')
        csrf = status['csrf_token']
        break
    except Exception:
        if time.monotonic() >= deadline:
            raise
        time.sleep(.2)
code, login = request('/auth/login', 'POST', {'password': 'offline-restart-test-password'})
assert code == 200 and login['authenticated'], login
csrf = login['csrf_token']
_, before = request('/status')
old = before['process_instance_id']
assert not before['restarting']
code, settings = request('/settings', 'PUT', {'max_download_task': 3})
assert code == 200 and settings['settings']['max_download_task'] == 3, settings
boots = [json.loads(line) for line in Path('/state/boots.jsonl').read_text().splitlines()]
assert boots[-1] == {'pid': 1, 'max_download_task': 2, 'workers': 2}, boots
code, accepted = request('/restart', 'POST', {})
assert code == 202 and accepted['process_instance_id'] == old and accepted['restarting'], accepted
assert not accepted['already_requested'], accepted

deadline = time.monotonic() + 45
while True:
    try:
        _, after = request('/status')
        if (after['process_instance_id'] != old and not after['restarting']
                and after.get('runtime', {}).get('running')):
            break
    except Exception:
        pass
    if time.monotonic() >= deadline:
        raise AssertionError('No new running program observed after restart')
    time.sleep(.2)
assert after['authenticated'], after
_, saved = request('/settings')
assert saved['settings']['max_download_task'] == 3, saved
assert saved['settings']['fixture_unknown'] == {'preserved': True}, saved
boots = [json.loads(line) for line in Path('/state/boots.jsonl').read_text().splitlines()]
assert boots == [{'pid': 1, 'max_download_task': 2, 'workers': 2},
                 {'pid': 1, 'max_download_task': 3, 'workers': 3}], boots
time.sleep(1.5)
_, stable = request('/status')
assert stable['process_instance_id'] == after['process_instance_id'] and not stable['restarting'], stable
print(json.dumps({'restart_accepted': True, 'new_program_observed': True,
    'session_retained': True, 'saved_settings_applied': True,
    'unknown_settings_preserved': True, 'no_restart_loop': True,
    'boots': boots, 'transport': 'injected offline fixture; no Telegram account accessed'}))
'''


def command(*args, check=True):
    result = subprocess.run(args, text=True, capture_output=True, timeout=100)
    if check and result.returncode:
        raise RuntimeError('Command failed: ' + ' '.join(args[:3]) + '\n' + result.stdout + result.stderr)
    return result


def inspect(name):
    data = json.loads(command('docker', 'inspect', name).stdout)[0]
    return {'id': data['Id'], 'image': data['Image'], 'pid': data['State']['Pid'],
        'started_at': data['State']['StartedAt'], 'restart_count': data['RestartCount'],
        'running': data['State']['Running'], 'restart_policy': data['HostConfig']['RestartPolicy']['Name'],
        'docker_socket_mounted': any(m['Destination'] == '/var/run/docker.sock' for m in data['Mounts'])}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--image', default='telegram-media-organizer:test')
    parser.add_argument('--image-source', action='store_true',
        help='Test the packaged /app source instead of bind-mounting this checkout')
    parser.add_argument('--output', help='Retain the redacted JSON verification summary here')
    args = parser.parse_args()
    name = 'tdl-program-restart-test-' + uuid.uuid4().hex[:10]
    with tempfile.TemporaryDirectory(prefix='tdl-program-restart-', dir=os.environ.get('TMPDIR')) as temp:
        folder = Path(temp)
        state = folder / 'state'
        sessions = state / 'sessions'
        sessions.mkdir(parents=True, mode=0o700)
        with sqlite3.connect(sessions / 'media_downloader.session') as db:
            db.execute('CREATE TABLE sessions (user_id INTEGER)')
            db.execute('INSERT INTO sessions VALUES (700)')
        (sessions / 'media_downloader.session').chmod(0o600)
        (state / 'config.yaml').write_text('''api_id: 12345
api_hash: offline-fixture
web_login_secret: offline-restart-test-password
web_host: 127.0.0.1
web_port: 5000
max_download_task: 2
max_concurrent_transmissions: 1
media_types: [video]
file_formats: {video: [all]}
save_path: /state/downloads
chat: []
fixture_unknown: {preserved: true}
''')
        (folder / 'launcher.py').write_text(LAUNCHER)
        (folder / 'probe.py').write_text(PROBE)
        try:
            source_mount = [] if args.image_source else ['-v', str(ROOT) + ':/app:ro']
            command('docker', 'run', '-d', '--name', name, '--restart', 'no', '--network', 'none',
                '--user', str(os.getuid()) + ':' + str(os.getgid()),
                '-e', 'PYTHONPATH=/app', '-e', 'PYTHONDONTWRITEBYTECODE=1',
                *source_mount, '-v', str(folder) + ':/fixture:ro',
                '-v', str(state) + ':/state', '--entrypoint', 'python', args.image,
                '/fixture/launcher.py', '--config', '/state/config.yaml',
                '--sessions-dir', '/state/sessions', '--state-dir', '/state/runtime')
            before = inspect(name)
            result = command('docker', 'exec', name, 'python', '/fixture/probe.py')
            probe = json.loads(result.stdout)
            after = inspect(name)
            assert before == after, {'before': before, 'after': after}
            assert after['running'] and after['restart_count'] == 0
            assert after['restart_policy'] == 'no' and not after['docker_socket_mounted']
            summary = dict(probe, container_identity_unchanged=True,
                container_started_at_unchanged=True, container_host_pid_unchanged=True,
                restart_count=after['restart_count'], restart_policy=after['restart_policy'],
                docker_socket_mounted=after['docker_socket_mounted'])
            if args.output:
                Path(args.output).write_text(json.dumps(summary, ensure_ascii=False, indent=2) + '\n')
            print(json.dumps(summary, ensure_ascii=False, indent=2))
        except Exception:
            logs = command('docker', 'logs', '--tail', '45', name, check=False)
            print(logs.stdout + logs.stderr)
            raise
        finally:
            command('docker', 'rm', '-f', name, check=False)


if __name__ == '__main__':
    main()
