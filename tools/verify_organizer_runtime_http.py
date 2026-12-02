"""Real loopback HTTP -> durable queue -> fixture client -> actual engine check.

This uses real local media bytes and an explicitly injected Telegram fixture.
It NEVER connects to Telegram or reads production configuration/sessions.
Run in a disposable --network none container; loopback HTTP still works there.
"""
import argparse
import asyncio
from datetime import datetime, timezone
import hashlib
import http.cookiejar
import json
from pathlib import Path
import secrets
import shutil
import sys
import threading
from types import SimpleNamespace
from typing import Any
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from werkzeug.serving import make_server
from module.organizer_web import create_app
from organizer import OrganizerEngine
from organizer_control import ConfigStore, JobStore
from organizer_control.runtime import TelegramRuntime
from organizer_control.service import ManagementService


def digest(path):
    h = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            h.update(chunk)
    return h.hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--video', required=True)
    parser.add_argument('--poster', required=True)
    parser.add_argument('--work-dir', required=True)
    parser.add_argument('--report', required=True)
    parser.add_argument('--source-reference', choices=('numeric', 'username', 'public-link'), default='numeric',
                        help='Exercise numeric IDs or public references using the same injected numeric chat.')
    args = parser.parse_args()
    root = Path(args.work_dir).absolute()
    root.mkdir(parents=True, exist_ok=False, mode=0o700)
    source_video, source_poster = Path(args.video).resolve(), Path(args.poster).resolve()
    assert source_video.is_file() and source_poster.is_file()
    inputs = root / 'download-fixture'
    inputs.mkdir()
    video, poster = inputs / source_video.name, inputs / source_poster.name
    shutil.copyfile(source_video, video)
    shutil.copyfile(source_poster, poster)
    output = root / 'archives'
    state = root / 'state'
    config = ConfigStore(root / 'config.yaml', state_dir=state)
    config.update_settings({'save_path': str(output)})
    engine = OrganizerEngine(state)
    jobs = JobStore(state / 'jobs.sqlite3')
    service = ManagementService(config, engine, jobs, state_dir=state)
    server = make_server('127.0.0.1', 0, create_app(service), threaded=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = 'http://127.0.0.1:' + str(server.server_port) + '/api/organizer'
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
    csrf = None
    checks = []
    runtime = None

    def check(name, condition):
        assert condition, name
        checks.append(name)

    def call(path, method='GET', body=None, expected=200, binary=False) -> Any:
        headers = {'Accept': 'application/json'}
        if csrf:
            headers['X-CSRF-Token'] = csrf
        payload = None
        if body is not None:
            payload = json.dumps(body).encode()
            headers['Content-Type'] = 'application/json'
        request = urllib.request.Request(url + path, data=payload, method=method, headers=headers)
        try:
            response = opener.open(request, timeout=20)
        except urllib.error.HTTPError as exc:
            response = exc
        with response:
            raw = response.read()
            data = raw if binary else json.loads(raw)
            check(method + ' ' + path + ' status ' + str(expected), response.status == expected)
            return data

    try:
        public = call('/status')
        csrf = public['csrf_token']
        check('public status does not disclose runtime', 'runtime' not in public)
        token = (state / 'bootstrap.token').read_text().strip()
        auth = call('/auth/setup', 'POST', {'setup_token': token, 'password': secrets.token_urlsafe(32)})
        csrf = auth['csrf_token']
        check('bootstrap authenticated', auth['authenticated'] is True)
        check('fresh authenticated service initially offline', call('/status')['runtime']['connected'] is False)
        revision = call('/settings')['revision']
        settings = call('/settings', 'PUT', {'settings': {'api_id': '456'}, 'revision': revision})
        check('api_id normalized to integer on HTTP save', type(settings['settings']['api_id']) is int and settings['settings']['api_id'] == 456)
        check('api_id integer survives independent readback', type(call('/settings')['settings']['api_id']) is int)
        secret_a, secret_b = secrets.token_urlsafe(24), secrets.token_urlsafe(24)
        secret_settings = call('/settings', 'PUT', {'settings': {'credentials': {'value': secret_a}, 'tokens': [secret_b]}})
        check('composite secret settings masked', secret_a not in json.dumps(secret_settings) and secret_b not in json.dumps(secret_settings))
        jobs.log('warning', 'Local fixture error: ' + secret_a + ' ' + secret_b)
        events = json.dumps(call('/events'))
        check('composite secret leaves removed from real HTTP events', secret_a not in events and secret_b not in events)
        numeric_chat_id = -10000012345
        source_reference = {'numeric': numeric_chat_id, 'username': '@fixture_channel',
                            'public-link': 'https://t.me/fixture_channel'}[args.source_reference]
        if args.source_reference != 'numeric':
            call('/channels', 'POST', {'chat_id': '@unavailable_fixture', 'enabled': True,
                 'listen': False, 'organizer': 'emby', 'output_dir': str(output)}, expected=201)
        channel = call('/channels', 'POST', {
            'chat_id': source_reference, 'title': '明确注入的本地测试客户端，不是真实频道',
            'enabled': True, 'listen': False, 'organizer': 'emby', 'authors': ['小智'],
            'output_dir': str(output),
        }, expected=201)['channel']
        if args.source_reference != 'numeric':
            check('public reference normalized on real HTTP save', channel['chat_id'] == '@fixture_channel')
        endpoint = '/channels/' + channel['id'] + '/backfill'
        for invalid in ({}, {'limit': 2}, {'date_start': ''}, {'start_id': 0}):
            rejected = call(endpoint, 'POST', invalid, expected=400)
            check('invalid range returns JSON error', 'error' in rejected)
        check('invalid ranges persisted no jobs', call('/jobs')['total'] == 0)
        queued = call(endpoint, 'POST', {'start_id': 12, 'end_id': 13, 'limit': 2}, expected=202)['job']
        check('offline range durable and queued', queued['status'] == 'queued' and jobs.get(queued['id'])['id'] == queued['id'])

        if args.source_reference == 'numeric':
            chat = SimpleNamespace(id=numeric_chat_id, title='Local injected Telegram fixture')
        else:
            from pyrogram import enums, types
            chat = types.Chat(id=numeric_chat_id, type=enums.ChatType.CHANNEL,
                              username='fixture_channel', title='Local injected Telegram fixture')
        shared = {'chat': chat, 'media_group_id': 'local-real-assets-album',
                  'date': datetime.now(timezone.utc), 'empty': False}
        first = SimpleNamespace(id=12, caption='日常\n\n社区作者： #小智\n\n日常玩耍。。。',
                                photo=SimpleNamespace(file_name=poster.name, mime_type='image/jpeg', file_size=poster.stat().st_size),
                                video=None, **shared)
        second = SimpleNamespace(id=13, caption=None, photo=None,
                                 video=SimpleNamespace(file_name=video.name, mime_type='video/mp4', file_size=video.stat().st_size), **shared)
        download_calls = []
        requests = []
        chat_requests = []
        resolution_requests = []
        resolution_chat = chat

        class InjectedTelegramFixture:
            is_connected = True

            async def get_chat(self, chat_id):
                resolution_requests.append(chat_id)
                if chat_id == '@unavailable_fixture':
                    raise TimeoutError('Local unrelated-source failure fixture')
                assert chat_id in (numeric_chat_id, '@fixture_channel'), 'unexpected source resolution'
                return resolution_chat

            async def get_messages(self, chat_id, message_ids):
                chat_requests.append(chat_id)
                assert chat_id == numeric_chat_id, 'message fetch must use fixed numeric source identity'
                requests.append(message_ids)
                records = {12: first, 13: second}
                if isinstance(message_ids, int):
                    return records.get(message_ids)
                return [records[mid] for mid in message_ids if mid in records]

            async def get_media_group(self, chat_id, message_id):
                chat_requests.append(chat_id)
                assert chat_id == numeric_chat_id, 'album fetch must use fixed numeric source identity'
                return [first, second]

        async def local_download(client, message, node):
            download_calls.append(message.id)
            return {'status': 'success', 'path': str(poster if message.id == 12 else video)}

        runtime = TelegramRuntime(service, InjectedTelegramFixture(), legacy_download=local_download)
        service.runtime = runtime
        if args.source_reference != 'numeric':
            incoming = asyncio.run(runtime.submit_message(chat.id, first, source='local_numeric_ingress_fixture'))
            check('unbound numeric ingress bypasses unrelated failed source', incoming is not None
                  and incoming['status'] == 'queued' and '@unavailable_fixture' in resolution_requests)
            check('numeric ingress pins intended peer', (incoming or {}).get('source', {}).get('chat_id') == numeric_chat_id)

        async def drain():
            assert runtime is not None
            for _ in range(20):
                if not await runtime.process_pending_once():
                    return
            raise AssertionError('Fixture queue did not drain within 20 jobs')

        asyncio.run(drain())
        completed = call('/jobs')
        check('real HTTP-created range consumed by runtime', jobs.get(queued['id'])['status'] == 'completed')
        check('one backfill plus one deduplicated album', completed['total'] == 2)
        check('all durable jobs complete', all(row['status'] == 'completed' for row in completed['jobs']))
        check('both album files downloaded only once', sorted(download_calls) == [12, 13])
        archives = call('/archives')
        check('one archive after complete album', archives['total'] == 1)
        item = archives['archives'][0]
        image = call(item['poster_url'].removeprefix('/api/organizer'), binary=True)
        check('manifest-backed HTTP poster bytes unchanged', image == source_poster.read_bytes())
        directory = Path(item['directory'])
        generated = directory / ('日常' + source_video.suffix)
        check('title plus original extension filename', generated.is_file())
        check('video sha256 unchanged', digest(generated) == digest(source_video))
        check('poster sha256 unchanged', digest(directory / 'poster.jpg') == digest(source_poster))
        document = ET.parse(directory / '日常.nfo').getroot()
        check('NFO title author director actor plot', document.findtext('title') == '日常' and document.findtext('director') == '小智'
              and document.findtext('actor/name') == '小智' and document.findtext('plot') == '日常玩耍。。。')
        check('no fabricated TMDB identifier', document.find('tmdbid') is None)
        check('original caption preserved', (directory / 'message.txt').read_text() == first.caption)
        original_inode = generated.stat().st_ino
        first.caption = '日常更新\n\n社区作者： #小智\n\n修改后的剧情'

        async def refresh():
            assert runtime is not None
            await runtime.submit_message(chat.id, first, source='local_edit_fixture')
            await drain()

        asyncio.run(refresh())
        refreshed = directory / ('日常更新' + source_video.suffix)
        check('metadata edit did not download again', sorted(download_calls) == [12, 13])
        check('metadata rename reused video inode', refreshed.is_file() and refreshed.stat().st_ino == original_inode)
        check('edited title and plot persisted', ET.parse(directory / '日常更新.nfo').findtext('title') == '日常更新'
              and ET.parse(directory / '日常更新.nfo').findtext('plot') == '修改后的剧情')
        check('edited archive readback deduplicated', call('/archives')['total'] == 1)
        if args.source_reference != 'numeric':
            check('public source resolved through client', '@fixture_channel' in resolution_requests)
            check('all media fetches use fixed numeric chat', bool(chat_requests)
                  and all(value == numeric_chat_id for value in chat_requests))
            message_jobs = [row for row in jobs.list()['jobs'] if row['kind'] == 'telegram_message']
            check('persisted message jobs retain numeric source identity', bool(message_jobs)
                  and all(row['source']['chat_id'] == numeric_chat_id for row in message_jobs))
            # Regression gate through the real offline HTTP ingress, not the
            # runtime-only enqueue adapter: an already known A must not become B.
            asyncio.run(runtime.stop())
            service.runtime = None
            pinned = call(endpoint, 'POST', {'start_id': 20, 'end_id': 20}, expected=202)['job']
            stored = jobs.get(pinned['id'])
            check('known-source HTTP job queued while offline', stored['status'] == 'queued'
                  and stored['step'] == 'waiting_connection')
            bindings = [stored['source'], stored['snapshot'], stored['payload'].get('source_binding') or {}]
            check('known numeric source persisted before worker execution',
                  any(value.get('chat_id') == numeric_chat_id for value in bindings))
            jobs = JobStore(state / 'jobs.sqlite3', recover=False, secrets_provider=config.secret_values)
            service.jobs = jobs
            resolution_chat = SimpleNamespace(id=-10000067890, username='fixture_channel')
            runtime = TelegramRuntime(service, InjectedTelegramFixture(), legacy_download=local_download)
            service.runtime = runtime
            before_fetches, before_downloads = len(chat_requests), len(download_calls)
            asyncio.run(drain())
            final_job = call('/jobs/' + pinned['id'])['job']
            check('rebound source after restart safely skipped', final_job['status'] == 'skipped'
                  and final_job['result']['reason'] == 'source_changed')
            check('rebound source did not fetch or download media', len(chat_requests) == before_fetches
                  and len(download_calls) == before_downloads)
            check('offline source rebind preserved existing archive', call('/archives')['total'] == 1
                  and digest(refreshed) == digest(source_video))
        report = {'passed': True, 'source_kind': 'real_loopback_http_with_injected_telegram_fixture',
                  'source_reference': args.source_reference,
                  'telegram_network_used': False, 'production_accessed': False,
                  'check_count': len(checks), 'checks': checks, 'work_directory': str(directory),
                  'download_calls': download_calls, 'video_sha256': digest(refreshed),
                  'poster_sha256': digest(directory / 'poster.jpg'), 'initial_job_count': completed['total']}
        target = Path(args.report)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(report, ensure_ascii=False, indent=2))
        print(json.dumps(report, ensure_ascii=False, indent=2))
    finally:
        if runtime is not None:
            asyncio.run(runtime.stop())
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


if __name__ == '__main__':
    main()
