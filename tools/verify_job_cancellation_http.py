"""Real HTTP cancellation acceptance with isolated, injected Telegram transport.

No Telegram connection, credentials, production state, or existing tasks are used.
Run inside a disposable --network none container; only loopback HTTP is needed.
"""
import argparse
import asyncio
import hashlib
import http.cookiejar
import json
from pathlib import Path
import secrets
import shutil
import sys
import threading
import time
from types import SimpleNamespace
import urllib.error
import urllib.request

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from werkzeug.serving import make_server
from module.organizer_web import create_app
from organizer import OrganizerEngine
from organizer_control import ConfigStore, JobStore
from organizer_control.runtime import TelegramRuntime
from organizer_control.service import ManagementService


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--poster', required=True, help='An isolated local JPEG fixture, never a production path.')
    parser.add_argument('--work-dir', required=True)
    parser.add_argument('--report', required=True)
    args = parser.parse_args()
    root = Path(args.work_dir).absolute()
    root.mkdir(parents=True, exist_ok=False, mode=0o700)
    state = root / 'state'
    cache = root / 'cache'
    cache.mkdir()
    poster = cache / 'fixture.jpg'
    shutil.copyfile(Path(args.poster).resolve(strict=True), poster)
    video = cache / 'synthetic-fixture.mp4'
    video.write_bytes(b'EXPLICITLY SYNTHETIC TRANSPORT FIXTURE\n' * 128)
    partial = cache / 'incomplete-transfer.part'
    fingerprints = {str(p): hashlib.sha256(p.read_bytes()).hexdigest() for p in (poster, video)}
    config = ConfigStore(root / 'config.yaml', state_dir=state)
    engine = OrganizerEngine(state)
    jobs = JobStore(state / 'jobs.sqlite3')
    service = ManagementService(config, engine, jobs, state_dir=state)
    app = create_app(service)
    server = make_server('127.0.0.1', 0, app, threaded=True)
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()
    url = f'http://127.0.0.1:{server.server_port}/api/organizer'
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
    csrf = None
    checks = []
    loop = asyncio.new_event_loop()
    loop_thread = threading.Thread(target=loop.run_forever, daemon=True)
    runtime = None
    events = {'started': threading.Event(), 'stopped': threading.Event()}
    transport_calls = []

    def check(name, condition):
        if not condition:
            raise AssertionError(name)
        checks.append(name)

    def call(path, method='GET', body=None, expected=200, use_csrf=True, anonymous=False):
        headers = {'Accept': 'application/json'}
        if use_csrf and csrf:
            headers['X-CSRF-Token'] = csrf
        payload = None
        if body is not None:
            headers['Content-Type'] = 'application/json'
            payload = json.dumps(body).encode('utf-8')
        request = urllib.request.Request(url + path, method=method, headers=headers, data=payload)
        client = urllib.request.build_opener() if anonymous else opener
        try:
            response = client.open(request, timeout=8)
        except urllib.error.HTTPError as error:
            response = error
        with response:
            result = json.loads(response.read())
            if response.status != expected:
                raise AssertionError(f'{method} {path}: expected {expected}, got {response.status}: {result}')
            return result

    def until(name, callback, timeout=12):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            value = callback()
            if value:
                checks.append(name)
                return value
            time.sleep(0.05)
        raise AssertionError(name + ': timed out')

    def row(identifier):
        return call('/jobs/' + identifier)['job']

    def find_message(message_id):
        return next((j for j in call('/jobs')['jobs']
                     if j['kind'] == 'telegram_message'
                     and j['source'].get('message_id') == message_id), None)

    chat_id = -10000077661
    chat = SimpleNamespace(id=chat_id, title='Local cancellation fixture')

    def message(mid):
        first = mid if mid % 2 else mid - 1
        return SimpleNamespace(
            id=mid, chat=chat, empty=False,
            media_group_id='cancel-fixture-' + str(first),
            caption='Cancellation fixture\n\n社区作者： #测试作者\n\nLocal isolated acceptance.' if mid % 2 else None,
            photo=SimpleNamespace(file_name=poster.name, mime_type='image/jpeg', file_size=poster.stat().st_size) if mid % 2 else None,
            video=SimpleNamespace(file_name=video.name, mime_type='video/mp4', file_size=video.stat().st_size) if not mid % 2 else None,
        )

    class InjectedTransport:
        is_connected = True

        async def get_messages(self, chat_id, message_ids):
            assert chat_id == chat.id
            return message(message_ids) if isinstance(message_ids, int) else [message(mid) for mid in message_ids]

        async def get_media_group(self, chat_id, message_id):
            assert chat_id == chat.id
            first = message_id if message_id % 2 else message_id - 1
            return [message(first), message(first + 1)]

    async def local_download(client, item, node):
        transport_calls.append(item.id)
        if item.id == 52:
            partial.write_bytes(b'preserved incomplete fixture bytes')
            events['started'].set()
            try:
                # Deliberately never reports progress and never finishes by itself.
                await asyncio.Event().wait()
            finally:
                events['stopped'].set()
        return {'status': 'success', 'path': str(poster if item.id % 2 else video)}

    try:
        csrf = call('/status')['csrf_token']
        token = (state / 'bootstrap.token').read_text().strip()
        auth = call('/auth/setup', 'POST', {'setup_token': token, 'password': secrets.token_urlsafe(32)})
        csrf = auth['csrf_token']
        check('isolated HTTP setup authenticated', auth['authenticated'] is True)
        channel = call('/channels', 'POST', {
            'chat_id': chat_id, 'title': 'Isolated cancellation acceptance',
            'enabled': True, 'listen': False, 'organizer': 'emby',
            'authors': ['测试作者'], 'output_dir': str(root / 'library'),
        }, expected=201)['channel']
        ingress = '/channels/' + channel['id'] + '/backfill'
        offline = call(ingress, 'POST', {'start_id': 41, 'end_id': 42, 'limit': 2}, expected=202)['job']
        endpoint = '/jobs/' + offline['id'] + '/cancel'
        call(endpoint, 'POST', {}, expected=401, anonymous=True)
        call(endpoint, 'POST', {}, expected=403, use_csrf=False)
        check('rejected unauthenticated/CSRF writes did not cancel', row(offline['id'])['status'] == 'queued')
        receipt = call(endpoint, 'POST', {}, expected=202)['job']
        check('offline queued cancel immediately terminal', receipt['id'] == offline['id'] and receipt['status'] == 'cancelled')
        check('exact HTTP readback confirms offline cancellation', row(offline['id'])['status'] == 'cancelled')
        check('idempotent HTTP cancel retains stable ID', call(endpoint, 'POST', {}, expected=202)['job']['id'] == offline['id'])
        restarted = JobStore(state / 'jobs.sqlite3')
        check('cancelled persists across store restart and is not claimed', restarted.get(offline['id'])['status'] == 'cancelled' and restarted.claim() is None)
        call('/jobs/' + offline['id'] + '/retry', 'POST', {}, expected=409)
        check('cancelled cannot be accidentally retried', row(offline['id'])['status'] == 'cancelled')
        parent = call(ingress, 'POST', {'start_id': 51, 'end_id': 52, 'limit': 2}, expected=202)['job']
        runtime = TelegramRuntime(service, InjectedTransport(), legacy_download=local_download)
        service.runtime = runtime
        loop_thread.start()
        asyncio.run_coroutine_threadsafe(runtime.start(), loop).result(timeout=8)
        until('real HTTP queue reaches blocked no-progress download', events['started'].is_set)
        active = until('backfill persisted real media child', lambda: find_message(51))
        check('backfill parent completed normally', row(parent['id'])['status'] == 'completed')
        check('active job was genuinely downloading', row(active['id'])['status'] == 'downloading')
        downloads = call('/downloads')
        check('compact transfer projection exposes real cancellable child', any(active['id'] in group.get('cancellable_job_ids', []) for group in downloads['message_groups']))
        call('/downloads/state', 'POST', {'state': 'pause'})
        check('pause readback applied before cancel', call('/downloads')['download_state'] == 'pause')
        receipt = call('/jobs/' + active['id'] + '/cancel', 'POST', {}, expected=202)['job']
        check('active cancellation receipt is not fabricated completion', receipt['id'] == active['id'] and receipt['status'] in ('cancelling', 'cancelled'))
        until('actual blocked download coroutine stopped', events['stopped'].is_set)
        until('exact-ID HTTP confirms active terminal cancellation', lambda: row(active['id'])['status'] == 'cancelled')
        check('cancel does not implicitly resume global pause', call('/downloads')['download_state'] == 'pause')
        check('incomplete transfer file was not deleted', partial.read_bytes() == b'preserved incomplete fixture bytes')
        check('cancelled incomplete media did not publish archive', call('/archives')['total'] == 0)
        check('runtime worker and poller survive individual cancel', call('/status')['runtime']['running'] is True)
        call('/downloads/state', 'POST', {'state': 'continue'})
        next_parent = call(ingress, 'POST', {'start_id': 61, 'end_id': 62, 'limit': 2}, expected=202)['job']
        until('next HTTP-created backfill completes', lambda: row(next_parent['id'])['status'] == 'completed')
        next_job = until('next HTTP-created media child persisted', lambda: find_message(61))
        until('worker continues and real organizer publishes next album', lambda: row(next_job['id'])['status'] == 'completed')
        library = call('/archives')
        check('real organizer archive visible through HTTP', library['total'] == 1)
        item = library['archives'][0]
        check('archive has real committed directory', Path(item['directory']).is_dir())
        call('/jobs/' + next_job['id'] + '/cancel', 'POST', {}, expected=409)
        check('completed archive cannot be misreported as cancelled', row(next_job['id'])['status'] == 'completed')
        check('all original fixture cache bytes preserved', all(Path(p).is_file() and hashlib.sha256(Path(p).read_bytes()).hexdigest() == value for p, value in fingerprints.items()))
        check('cancelled jobs retained in audit/filter readback', call('/jobs?status=cancelled')['total'] == 2)
        check('no cancelled source downloaded again', transport_calls.count(52) == 1 and 41 not in transport_calls)
        report = {
            'passed': True, 'telegram_network_used': False, 'production_accessed': False,
            'transport': 'explicitly injected blocked async fixture',
            'media': 'locally generated JPEG and explicitly synthetic video bytes',
            'http': 'real loopback Flask server with cookies and CSRF',
            'check_count': len(checks), 'checks': checks,
            'cancelled_job_ids': [offline['id'], active['id']],
            'next_completed_job_id': next_job['id'], 'download_calls': transport_calls,
        }
        target = Path(args.report)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(report, ensure_ascii=False, indent=2))
        print(json.dumps(report, ensure_ascii=False, indent=2))
    finally:
        if runtime is not None and loop.is_running():
            asyncio.run_coroutine_threadsafe(runtime.stop(), loop).result(timeout=15)
        if loop.is_running():
            loop.call_soon_threadsafe(loop.stop)
            loop_thread.join(timeout=8)
        loop.close()
        server.shutdown()
        server.server_close()
        server_thread.join(timeout=5)


if __name__ == '__main__':
    main()
