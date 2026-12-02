"""Real HTTP -> durable queue -> runtime -> restricted Emby worker regressions.

Only Telegram transport/download bytes are injected. Every config, plugin,
SQLite database and archive belongs to pytest's temporary directory.
"""
import copy
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from module.organizer_web import create_app
from organizer import OrganizerEngine
from organizer_control.config import ConfigStore
from plugins.emby.schemas.options import RATING_OPTIONS
from organizer_control.jobs import JobStore
from organizer_control.runtime import TelegramRuntime
from organizer_control.service import ManagementService


CHAT_ID = -1001234567890
RATINGS = ('', 'G', 'PG', 'PG-13', 'R', 'NC-17', 'TV-Y', 'TV-Y7', 'TV-G', 'TV-PG', 'TV-14', 'TV-MA')
MESSAGE_DATE = datetime(2024, 2, 29, 0, 30, 15, 123456, timezone(timedelta(hours=8)))
MISSING = object()


class RatingHarness:
    def __init__(self, root):
        self.root = root
        self.state = root / 'state'
        self.path = root / 'config.yaml'
        self.path.write_text('chat: []\n', encoding='utf-8')
        self.output = root / 'library'
        self.downloads = []
        self.legacy_calls = []
        self.group = []
        for mid, kind, data in ((10, 'photo', b'synthetic-poster'), (11, 'video', b'synthetic-video')):
            media = SimpleNamespace(file_name='poster.jpg' if kind == 'photo' else 'source.mp4',
                                    mime_type='image/jpeg' if kind == 'photo' else 'video/mp4',
                                    file_size=len(data))
            self.group.append(SimpleNamespace(
                id=mid, chat=SimpleNamespace(id=CHAT_ID, title='Synthetic source'),
                date=MESSAGE_DATE, media_group_id='synthetic-rating-album',
                caption='离线评级作品\n作者： #合成作者\n合成简介' if mid == 10 else None,
                photo=media if kind == 'photo' else None, video=media if kind == 'video' else None,
                text=None, empty=False,
            ))
        self.data = {10: b'synthetic-poster', 11: b'synthetic-video'}
        self.client = SimpleNamespace(is_connected=True, get_messages=self.get_messages,
                                      get_media_group=self.get_media_group)
        self.attach()

    def attach(self):
        self.config = ConfigStore(self.path, state_dir=self.state)
        self.jobs = JobStore(self.state / 'jobs.sqlite3')
        self.engine = OrganizerEngine(self.state)
        # Spies delegate to the real restricted worker and real archive IO.
        self.engine.preview = Mock(wraps=self.engine.preview)
        self.engine.organize = Mock(wraps=self.engine.organize)
        self.service = ManagementService(self.config, self.engine, self.jobs, state_dir=self.state)
        self.http = create_app(self.service).test_client()
        csrf = self.http.get('/api/organizer/status').get_json()['csrf_token']
        bootstrap = self.state / 'bootstrap.token'
        body = {'password': 'isolated-rating-regression-password'}
        route = '/auth/login'
        if bootstrap.exists():
            body['setup_token'] = bootstrap.read_text().strip()
            route = '/auth/setup'
        response = self.http.post('/api/organizer' + route, json=body, headers={'X-CSRF-Token': csrf})
        assert response.status_code == 200, response.get_json()
        self.headers = {'X-CSRF-Token': response.get_json()['csrf_token']}
        self.runtime = TelegramRuntime(
            self.service, self.client, legacy_app=SimpleNamespace(download_state='continue'),
            legacy_download=self.download, legacy_process=self.legacy_process,
        )
        self.service.runtime = self.runtime

    async def restart(self):
        await self.runtime.stop()
        self.attach()

    async def get_messages(self, chat_id, message_ids):
        assert chat_id == CHAT_ID
        ids = [message_ids] if isinstance(message_ids, int) else message_ids
        return [message for message in self.group if message.id in ids]

    async def get_media_group(self, chat_id, message_id):
        assert chat_id == CHAT_ID
        assert message_id in (10, 11)
        return list(self.group)

    async def download(self, client, message, node):
        assert client is self.client
        self.downloads.append(message.id)
        path = self.root / 'cache' / str(message.id)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(self.data[message.id])
        return {'status': 'success', 'path': str(path)}

    async def legacy_process(self, client, group, channel):
        self.legacy_calls.append((client, group, copy.deepcopy(channel)))
        return {'accepted': True}

    def request(self, method, route, body):
        return self.http.open('/api/organizer' + route, method=method, json=body, headers=self.headers)

    def create_channel(self, rating='', organizer='emby'):
        response = self.request('POST', '/channels', {
            'chat_id': CHAT_ID, 'organizer': organizer, 'rating': rating,
            'enabled': True, 'listen': False, 'authors': ['合成作者'],
            'media_types': ['photo', 'video'], 'output_dir': str(self.output),
        })
        assert response.status_code == 201, response.get_json()
        self.channel_id = response.get_json()['channel']['id']
        return self.channel()

    def channel(self):
        response = self.http.get('/api/organizer/channels')
        assert response.status_code == 200, response.get_json()
        matches = [row for row in response.get_json()['channels'] if row['id'] == self.channel_id]
        assert len(matches) == 1
        return matches[0]

    def edit_channel(self, **patch):
        response = self.request('PUT', '/channels/' + self.channel_id, patch)
        assert response.status_code == 200, response.get_json()
        return self.channel()

    def job(self, identifier):
        response = self.http.get('/api/organizer/jobs/' + identifier)
        assert response.status_code == 200, response.get_json()
        return response.get_json()['job']

    def backfill(self):
        response = self.request('POST', '/channels/' + self.channel_id + '/backfill',
                                {'start_id': 10, 'end_id': 11, 'limit': 2})
        assert response.status_code == 202, response.get_json()
        return self.job(response.get_json()['job']['id'])

    def message_jobs(self):
        response = self.http.get('/api/organizer/jobs')
        assert response.status_code == 200, response.get_json()
        body = response.get_json()
        assert len(body['jobs']) == body['total']
        return [row for row in body['jobs'] if row['kind'] == 'telegram_message']

    def assert_engine_options(self, rating, *, organized=True, version=1):
        calls = self.engine.preview.call_args_list
        assert calls, 'the runtime must really call preview'
        for call in calls:
            options = call.args[-1]
            assert options['rating'] == rating
            assert type(options['rating']) is str
            assert options['plugin_version'] == version
            assert options['expected_media_count'] == 2
            assert options['expected_media_ids'] == ['10', '11']
        if organized:
            self.engine.organize.assert_called_once()
            assert self.engine.organize.call_args.args[-1] == calls[-1].args[-1]

    def assert_archive(self, identifier, rating, premiered='2024-02-29'):
        import xml.etree.ElementTree as ET

        row = self.job(identifier)
        assert row['status'] == 'completed', row
        item = row['result']['items'][0]
        nfo = ET.parse(item['nfo']).getroot()
        assert nfo.findtext('customrating') == (rating or None)
        assert len(nfo.findall('customrating')) == (1 if rating else 0)
        assert nfo.find('rating') is None
        assert nfo.find('mpaa') is None
        assert nfo.findtext('premiered') == premiered
        assert nfo.findtext('year') == (premiered[:4] if premiered else None)
        assert Path(item['video']).read_bytes() == self.data[11]
        return row, json.loads(Path(item['message_json']).read_text(encoding='utf-8'))


@pytest.fixture
def harness(tmp_path):
    return RatingHarness(tmp_path)


def test_http_rating_allowlist_is_exact_atomic_and_persisted(harness):
    h = harness
    assert RATING_OPTIONS == RATINGS
    h.create_channel()
    for rating in RATINGS:
        saved = h.edit_channel(rating=rating)
        assert saved['rating'] == rating
        assert type(saved['rating']) is str
        assert ConfigStore(h.path, state_dir=h.state).channels()[0]['rating'] == rating
    before = h.path.read_bytes()
    for rating in ('PG-14', 'NR', 'r', ' R', 'R ', 13, 13.5, False, None, [], {}):
        for method, route, patch in (
                ('PUT', '/channels/' + h.channel_id, {'rating': rating}),
                ('POST', '/channels', {'chat_id': -1009999999999, 'organizer': 'emby', 'rating': rating})):
            response = h.request(method, route, patch)
            assert response.status_code == 400, (rating, response.get_json())
            assert h.path.read_bytes() == before
        response = h.request('POST', '/plugins/emby/preview', {
            'message': {'caption': 'Synthetic', 'media': []}, 'options': {'rating': rating},
        })
        assert response.status_code == 400, (rating, response.get_json())
    assert h.channel()['rating'] == 'TV-MA'


@pytest.mark.parametrize('rating', RATINGS)
def test_http_preview_preserves_rating_strings_and_exact_nfo_tags(harness, rating):
    import xml.etree.ElementTree as ET

    h = harness
    response = h.request('POST', '/plugins/emby/preview', {
        'message': {'chat_id': CHAT_ID, 'message_id': 10, 'date': MESSAGE_DATE.isoformat(),
                    'caption': 'Synthetic\n作者： #合成作者\nPlot',
                    'media': [{'id': '10', 'type': 'photo'}, {'id': '11', 'type': 'video'}]},
        'options': {'rating': rating},
    })
    assert response.status_code == 200, response.get_json()
    body = response.get_json()
    # HTTP envelope contains the real plan returned by the worker.
    preview = body.get('preview', body)
    nfo = ET.fromstring(next(file['text'] for file in preview['items'][0]['files'] if file['role'] == 'nfo'))
    assert nfo.findtext('customrating') == (rating or None)
    assert nfo.find('rating') is None
    assert nfo.find('mpaa') is None
    assert nfo.findtext('premiered') == '2024-02-29'
    assert nfo.findtext('year') == '2024'
    assert not h.output.exists()


@pytest.mark.parametrize('rating', ('PG-13', ''))
def test_live_ingress_queue_rating_survives_edits_and_restart(harness, rating):
    import asyncio

    async def scenario():
        h = harness
        h.create_channel(rating)
        queued = await h.runtime.submit_message(CHAT_ID, h.group[0])
        assert queued['status'] == 'queued'
        assert h.job(queued['id'])['snapshot']['rating'] == rating
        assert h.job(queued['id'])['payload']['message']['date'] == MESSAGE_DATE.isoformat()
        h.assert_engine_options(rating, organized=False)
        h.edit_channel(rating='TV-MA')
        # Refetched Telegram objects may change, but the queued JSON date is fixed.
        for message in h.group:
            message.date = datetime(2030, 1, 1, tzinfo=timezone.utc)
        await h.restart()
        assert h.channel()['rating'] == 'TV-MA'
        assert await h.runtime.process_pending_once()
        finished, source = h.assert_archive(queued['id'], rating)
        assert finished['snapshot']['rating'] == rating
        assert source['date'] == MESSAGE_DATE.isoformat()
        h.assert_engine_options(rating)
        assert h.downloads == [10, 11]
        await h.runtime.stop()

    asyncio.run(scenario())


@pytest.mark.parametrize('rating', ('TV-14', ''))
def test_http_backfill_freezes_rating_before_scan_and_child_execution(harness, rating):
    import asyncio

    async def scenario():
        h = harness
        h.create_channel(rating)
        parent = h.backfill()
        assert parent['snapshot']['rating'] == rating
        h.edit_channel(rating='G')
        await h.restart()
        assert await h.runtime.process_pending_once()  # scan using backfill snapshot
        assert h.job(parent['id'])['status'] == 'completed'
        children = h.message_jobs()
        assert len(children) == 1
        child = children[0]
        assert child['status'] == 'queued'
        assert child['snapshot']['rating'] == rating
        h.assert_engine_options(rating, organized=False)
        h.edit_channel(rating='NC-17')
        assert await h.runtime.process_pending_once()
        h.assert_archive(child['id'], rating)
        assert h.job(parent['id'])['snapshot']['rating'] == rating
        h.assert_engine_options(rating)
        await h.runtime.stop()

    asyncio.run(scenario())


def test_http_retry_uses_frozen_rating_and_does_not_download_again(harness):
    import asyncio

    async def scenario():
        h = harness
        h.create_channel('R')
        queued = await h.runtime.submit_message(CHAT_ID, h.group[0])
        h.engine.organize.side_effect = OSError('synthetic first publication failure')
        assert await h.runtime.process_pending_once()
        failed = h.job(queued['id'])
        assert failed['status'] == 'failed'
        assert failed['payload']['stage'] == 'organizing'
        h.assert_engine_options('R')
        downloaded = list(h.downloads)
        h.edit_channel(rating='G')
        response = h.request('POST', '/jobs/' + queued['id'] + '/retry', {})
        assert response.status_code == 202, response.get_json()
        assert h.job(queued['id'])['snapshot']['rating'] == 'R'
        await h.restart()
        assert await h.runtime.process_pending_once()
        h.assert_archive(queued['id'], 'R')
        h.assert_engine_options('R')
        assert h.downloads == downloaded
        await h.runtime.stop()

    asyncio.run(scenario())


def test_backfill_parse_failure_retry_keeps_original_rating(harness):
    import asyncio

    async def scenario():
        h = harness
        h.create_channel('TV-PG')
        h.backfill()
        h.edit_channel(rating='G')
        h.engine.preview.side_effect = ValueError('synthetic parse failure')
        assert await h.runtime.process_pending_once()
        children = h.message_jobs()
        assert len(children) == 1
        child = children[0]
        assert child['status'] == 'failed'
        assert child['step'] == 'parse_failed'
        assert child['snapshot']['rating'] == 'TV-PG'
        assert h.downloads == []
        h.engine.preview.reset_mock(side_effect=True)
        h.edit_channel(rating='NC-17')
        response = h.request('POST', '/jobs/' + child['id'] + '/retry', {})
        assert response.status_code == 202, response.get_json()
        assert await h.runtime.process_pending_once()
        h.assert_archive(child['id'], 'TV-PG')
        h.assert_engine_options('TV-PG')
        await h.runtime.stop()

    asyncio.run(scenario())


@pytest.mark.parametrize('kind', ('backfill', 'telegram_message'))
def test_pre_feature_jobs_without_rating_never_inherit_current_channel(harness, kind):
    import asyncio

    async def scenario():
        h = harness
        h.create_channel('TV-MA')
        queued = h.backfill() if kind == 'backfill' else await h.runtime.submit_message(CHAT_ID, h.group[0])
        # Model an already-persisted pre-feature job; mutate only this temp DB.
        snapshot = dict(queued['snapshot'])
        snapshot.pop('rating')
        snapshot.pop('plugin_options')  # Neither representation existed before this feature.
        with h.jobs._connection() as conn:
            conn.execute('UPDATE jobs SET snapshot=? WHERE id=?', (json.dumps(snapshot), queued['id']))
        await h.restart()
        assert await h.runtime.process_pending_once()
        if kind == 'backfill':
            queued = h.message_jobs()[0]
            assert queued['snapshot']['rating'] == ''
            assert await h.runtime.process_pending_once()
        h.assert_archive(queued['id'], '')
        h.assert_engine_options('')
        await h.runtime.stop()

    asyncio.run(scenario())


def test_parse_failure_snapshot_keeps_first_options_after_channel_edit(harness):
    import asyncio

    async def scenario():
        h = harness
        h.create_channel('PG-13')
        preview = h.engine.preview._mock_wraps

        def changed_after_parse(*args):
            preview(*args)  # Exercise the real restricted worker first.
            h.edit_channel(rating='TV-MA')
            raise ValueError('synthetic post-parse failure')

        h.engine.preview.side_effect = changed_after_parse
        failed = await h.runtime.submit_message(CHAT_ID, h.group[0])
        assert failed['status'] == 'failed'
        assert failed['step'] == 'parse_failed'
        assert h.job(failed['id'])['snapshot']['plugin_options'] == {'rating': 'PG-13'}
        h.assert_engine_options('PG-13', organized=False)
        response = h.request('POST', '/jobs/' + failed['id'] + '/retry', {})
        assert response.status_code == 202, response.get_json()
        await h.restart()
        assert await h.runtime.process_pending_once()
        h.assert_archive(failed['id'], 'PG-13')
        h.assert_engine_options('PG-13')
        await h.runtime.stop()

    asyncio.run(scenario())


@pytest.mark.parametrize(('value', 'premiered'), (
    (MESSAGE_DATE, '2024-02-29'),
    (datetime(2026, 12, 1, 9, 10, 11), '2026-12-01'),
    ('2000-02-29', '2000-02-29'),
    ('2026-12-01T23:59:59Z', '2026-12-01'),
    ('2026-12-01 09:10:11+08:00', '2026-12-01'),
    (MISSING, None), (None, None), ('', None), (123, None), ('not-a-date', None),
    ('0000-01-01', None), ('1900-02-29', None), ('2023-02-29', None),
    ('2024-04-31', None), ('2024-13-01', None), ('2024-01-00', None),
    ('2026-12-01Tgarbage', None), ('2026-12-01T', None), ('2026-12-01 trailing', None),
    ('2026-12-01T24:00:00', None), ('2026-12-01T23:60:00', None),
    ('2026-12-01T23:59:60', None), ('2026-12-01T12:00:00+24:00', None),
))
def test_message_date_serialization_reaches_real_nfo_or_is_omitted(harness, value, premiered):
    import asyncio

    async def scenario():
        h = harness
        h.create_channel()
        for message in h.group:
            if value is MISSING:
                del message.date
            else:
                message.date = value
        queued = await h.runtime.submit_message(CHAT_ID, h.group[0])
        assert queued['status'] == 'queued', queued
        assert isinstance(h.job(queued['id'])['payload']['message']['date'], str)
        assert await h.runtime.process_pending_once()
        h.assert_archive(queued['id'], '', premiered)
        h.assert_engine_options('')
        await h.runtime.stop()

    asyncio.run(scenario())


@pytest.mark.parametrize('ingress', ('submit', 'poll', 'runtime_backfill'))
def test_every_runtime_ingress_pins_rating_before_later_channel_edits(harness, ingress):
    import asyncio

    async def scenario():
        h = harness
        h.create_channel('PG')
        if ingress == 'submit':
            child = await h.runtime.submit_message(CHAT_ID, h.group[0])
        elif ingress == 'poll':
            h.edit_channel(listen=True)
            await h.runtime.poll_once()  # establish the forward-only edge
            assert h.message_jobs() == []
            for message in h.group:
                message.id += 2
            h.data = {12: h.data[10], 13: h.data[11]}
            async def album(chat_id, message_id):
                assert chat_id == CHAT_ID
                assert message_id in (12, 13)
                return list(h.group)
            async def history(chat_id, limit=1, offset_id=0):
                assert chat_id == CHAT_ID
                for message in sorted(h.group, key=lambda item: item.id, reverse=True)[:limit]:
                    yield message
            h.client.get_media_group = album
            h.client.get_chat_history = history
            await h.runtime.poll_once()
            children = h.message_jobs()
            assert len(children) == 1
            child = children[0]
        else:
            from organizer_control.runtime import OrganizerRuntimeService
            # This separate supported runtime service has its own enqueue path.
            service = OrganizerRuntimeService(h.config, h.jobs, h.engine)
            runtime = TelegramRuntime(service, h.client)
            parent = await runtime.enqueue_backfill(h.channel_id, {'start_id': 10, 'end_id': 11, 'limit': 2})
            assert h.job(parent['id'])['snapshot']['rating'] == 'PG'
            h.edit_channel(rating='R')
            assert await h.runtime.process_pending_once()
            child = h.message_jobs()[0]
            await runtime.stop()
        assert child['snapshot']['rating'] == 'PG'
        h.edit_channel(rating='TV-MA')
        assert await h.runtime.process_pending_once()
        row = h.job(child['id'])
        assert row['status'] == 'completed', row
        import xml.etree.ElementTree as ET
        assert ET.parse(row['result']['items'][0]['nfo']).findtext('customrating') == 'PG'
        for call in h.engine.preview.call_args_list:
            assert call.args[-1]['rating'] == 'PG'
        assert h.engine.organize.call_args.args[-1]['rating'] == 'PG'
        await h.runtime.stop()

    # The poller needs this transport method to establish its initial edge.
    async def history(chat_id, limit=1, offset_id=0):
        assert chat_id == CHAT_ID
        for message in sorted(harness.group, key=lambda item: item.id, reverse=True)[:limit]:
            yield message
    harness.client.get_chat_history = history
    asyncio.run(scenario())


def test_http_versioned_upgrade_preserves_saved_rule_and_old_queued_work(harness):
    import asyncio

    async def scenario():
        h = harness
        builtin = h.engine.plugins.get('emby')['code']
        # A saved legacy rule has the previous NFO behavior (no rating/date).
        start = builtin.index('        rating = options.get(')
        end = builtin.index('        nfo += "  <plot>"', start)
        legacy = builtin[:start] + builtin[end:]
        response = h.request('PUT', '/plugins/emby', {
            'code': legacy, 'expected_version': 1,
            'name': 'Synthetic saved rule', 'filename': 'saved_emby.py',
        })
        assert response.status_code == 200, response.get_json()
        old = response.get_json()['plugin']
        assert old['version'] == 2
        h.create_channel('PG')
        queued = await h.runtime.submit_message(CHAT_ID, h.group[0])
        assert queued['plugin_version'] == old['version']
        await h.restart()
        saved = h.http.get('/api/organizer/plugins/emby').get_json()['plugin']
        assert saved['code'] == legacy  # new built-in never overwrites saved state
        assert saved['version'] == old['version']
        checked = h.request('POST', '/plugins/validate', {'code': builtin})
        assert checked.status_code == 200 and checked.get_json()['valid'] is True
        response = h.request('PUT', '/plugins/emby', {'code': builtin, 'expected_version': old['version']})
        assert response.status_code == 200, response.get_json()
        upgraded = h.http.get('/api/organizer/plugins/emby').get_json()['plugin']
        assert upgraded['code'] == builtin
        assert upgraded['version'] > old['version']
        assert upgraded['name'] == old['name']
        assert upgraded['filename'] == old['filename']
        assert await h.runtime.process_pending_once()
        finished, _ = h.assert_archive(queued['id'], '', premiered=None)
        assert finished['plugin_version'] == old['version']
        assert finished['snapshot']['rating'] == 'PG'
        h.assert_engine_options('PG', version=old['version'])
        h.engine.preview.reset_mock()
        h.engine.organize.reset_mock()
        # An explicit new enqueue, not a rewritten historical snapshot, uses v3.
        current = await h.runtime.submit_message(CHAT_ID, h.group[0])
        assert current['id'] != queued['id']
        assert current['plugin_version'] == upgraded['version']
        assert await h.runtime.process_pending_once()
        h.assert_archive(current['id'], 'PG')
        h.assert_engine_options('PG', version=upgraded['version'])
        assert h.job(queued['id'])['plugin_version'] == old['version']
        await h.runtime.stop()

    asyncio.run(scenario())


def test_ordinary_download_ignores_rating_and_never_calls_emby(harness):
    import asyncio

    async def scenario():
        h = harness
        assert h.create_channel('TV-MA', organizer='')['rating'] == ''
        h.backfill()
        assert await h.runtime.process_pending_once()
        rows = h.jobs.list()['jobs']
        children = [row for row in rows if row['kind'] == 'legacy_message']
        assert len(children) == 1
        assert 'rating' not in children[0]['snapshot']
        assert await h.runtime.process_pending_once()
        assert h.job(children[0]['id'])['status'] == 'completed'
        assert len(h.legacy_calls) == 1
        assert h.downloads == []
        h.engine.preview.assert_not_called()
        h.engine.organize.assert_not_called()
        assert not h.output.exists()
        await h.runtime.stop()

    asyncio.run(scenario())
