"""Authenticated real HTTP + SQLite + restricted worker routing acceptance."""
import asyncio
import copy
import json
import threading
import urllib.error
import urllib.request
import http.cookiejar
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from werkzeug.serving import make_server

from organizer import OrganizerEngine
from organizer.packages import PackageCatalog
from organizer_control.config import ConfigStore
from organizer_control.jobs import JobStore
from organizer_control.runtime import TelegramRuntime
from organizer_control.service import ManagementService
from module.organizer_web import create_app


class HTTPHarness:
    def __init__(self, root):
        self.root = root
        self.catalog = PackageCatalog(root / 'empty-packages')
        self.state = root / 'state'
        self.engine = OrganizerEngine(self.state, packages=self.catalog)
        self.config = ConfigStore(root / 'config.yaml', packages=self.catalog, plugin_state_dir=self.state)
        self.jobs = JobStore(self.state / 'jobs.sqlite3')
        self.service = ManagementService(self.config, self.engine, self.jobs, state_dir=self.state)
        self.server = make_server('127.0.0.1', 0, create_app(self.service), threaded=True)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = 'http://127.0.0.1:' + str(self.server.server_port) + '/api/organizer'
        self.http = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        self.csrf = self.request('GET', '/status')[1]['csrf_token']
        token = (self.state / 'bootstrap.token').read_text().strip()
        status, data = self.request('POST', '/auth/setup', {'setup_token': token, 'password': 'synthetic-routing-password'})
        assert status == 200, data
        self.csrf = data['csrf_token']
        self.downloads = []

    def request(self, method, route, data=None, *, csrf=True):
        headers = {'Content-Type': 'application/json'}
        if csrf:
            headers['X-CSRF-Token'] = self.csrf if hasattr(self, 'csrf') else ''
        req = urllib.request.Request(self.base + route, method=method,
                                     data=None if data is None else json.dumps(data).encode(), headers=headers)
        try:
            response = self.http.open(req, timeout=10)
        except urllib.error.HTTPError as exc:
            response = exc
        with response:
            return response.status, json.load(response)

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)


@pytest.fixture
def h(tmp_path):
    harness = HTTPHarness(tmp_path)
    try:
        yield harness
    finally:
        harness.close()


def test_preview_public_route_is_read_only_authenticated_json_csrf(h):
    draft = {'organizer': '', 'routing_mode': 'single', 'organizer_rules': []}
    message = {'chat_id': -100123, 'message_id': 1, 'caption': 'unknown', 'media': []}
    status, result = h.request('POST', '/routing/preview', {'channel': draft, 'message': message})
    assert status == 200, result
    assert result['status'] == 'unmatched'
    assert result['trace'] == []
    assert not h.config.path.exists()
    assert h.jobs.list()['total'] == 0
    assert h.downloads == []
    assert h.request('POST', '/routing/preview', {'channel': draft, 'message': message}, csrf=False)[0] == 403
    assert h.request('POST', '/routing/preview', {'channel': draft, 'message': message, 'code': 'x=1'})[0] == 400


def script(prefix, *, require_author=False, bad_plan=False, error=False):
    return '''
def match(message, options):
    caption = message.get("caption", "")
    if not (caption.startswith(PREFIX) or PREFIX == "*"):
        return {"status": "unmatched", "reason": "other format"}
    author = caption.split("author=", 1)[1].split()[0] if "author=" in caption else ""
    if REQUIRE and not author:
        return {"status": "rejected", "reason": "missing author"}
    if options.get("authors") and author not in options["authors"]:
        return {"status": "rejected", "reason": "author denied"}
    if ERROR:
        raise ValueError("synthetic matcher failure")
    return {"status": "matched", "reason": "recognized", "metadata": {"author": author}}
def parse(message, options):
    caption = message.get("caption", "")
    author = caption.split("author=", 1)[1].split()[0] if "author=" in caption else ""
    return {"metadata": {"title": "synthetic", "author": author, "plot": ""}}
def plan(message, parsed, options):
    if BAD:
        return {"items": []}
    return {"required_media": [m["id"] for m in message["media"]], "items": [{"key": "one", "directory": safe_component(options.get("prefix", PREFIX)), "files": [{"path": str(m["id"]) + ".bin", "media_id": m["id"]} for m in message["media"]] + [{"path": "policy.txt", "text": options.get("prefix", PREFIX)}]}]}
'''.replace('PREFIX', repr(prefix)).replace('REQUIRE', repr(require_author)).replace('BAD', repr(bad_plan)).replace('ERROR', repr(error))


def install(h, identifier, code):
    status, result = h.request('POST', '/plugins', {'id': identifier, 'name': identifier, 'filename': identifier + '.py', 'code': code})
    assert status == 201, result


def rules():
    return [dict(id='rule-a', plugin_id='a', enabled=True, authors=[], plugin_options={'prefix': 'A-out'}),
            dict(id='rule-b', plugin_id='b', enabled=True, authors=[], plugin_options={'prefix': 'B-out'})]


def save(h, values=None):
    payload = dict(chat_id=-100123, enabled=True, listen=False, output_dir=str(h.root / 'out'),
                   routing_mode='first_match', organizer_rules=rules())
    payload.update(values or {})
    status, result = h.request('POST', '/channels', payload)
    assert status == 201, result
    return result['channel']


def album(caption):
    chat = SimpleNamespace(id=-100123, title='Synthetic channel')
    result = []
    for number, kind in [(10, 'photo'), (11, 'video')]:
        attributes = dict(id=number, chat=chat, date=datetime(2026, 1, 1, tzinfo=timezone.utc),
                          media_group_id='synthetic-album', caption=caption if number == 10 else None,
                          empty=False, text=None)
        attributes.update({key: None for key in ['photo', 'video', 'audio', 'document', 'voice', 'video_note', 'animation', 'sticker']})
        attributes[kind] = SimpleNamespace(file_name=str(number) + '.bin', mime_type='video/mp4' if kind == 'video' else 'image/jpeg', file_size=4)
        result.append(SimpleNamespace(**attributes))
    return result


class Client:
    is_connected = True

    def __init__(self, group):
        self.group = group

    async def get_messages(self, chat_id, message_ids):
        ids = message_ids if isinstance(message_ids, list) else [message_ids]
        return [entry for entry in self.group if entry.id in ids]

    async def get_media_group(self, chat_id, message_id):
        return self.group


def runtime(h, group, callback=None):
    async def download(client, message, node):
        h.downloads.append(message.id)
        if callback:
            callback(message.id)
        target = h.root / ('media-' + str(message.id))
        target.write_bytes(b'data')
        return {'status': 'success', 'path': str(target)}
    result = TelegramRuntime(h.service, Client(group), legacy_download=download)
    h.service.runtime = result
    return result


@pytest.mark.parametrize('caption,expected', [('A author=Alice', 'a'), ('B author=Bob', 'b')])
def test_real_runtime_selects_one_rule_and_persists_deduped_io(h, caption, expected):
    install(h, 'a', script('A', require_author=True))
    install(h, 'b', script('B'))
    channel = save(h)
    group = album(caption)
    rt = runtime(h, group)
    async def run():
        job = await rt.submit_message(-100123, group[0])
        duplicate = await rt.submit_message(-100123, group[1])
        assert job['id'] == duplicate['id']
        assert job['plugin_id'] == expected
        assert job['snapshot']['rule_id'] == 'rule-' + expected
        assert job['snapshot']['organizer'] == expected
        assert job['snapshot']['plugin_options']['prefix'] == expected.upper() + '-out'
        assert await rt.process_pending_once()
        return h.jobs.get(job['id'])
    result = asyncio.run(run())
    assert result['status'] == 'completed', result
    assert h.downloads == [10, 11]
    assert (h.root / 'out' / (expected.upper() + '-out') / 'policy.txt').read_text() == expected.upper() + '-out'


@pytest.mark.parametrize('mode,caption,expected', [('unknown', 'advertisement', 'skipped'),
                                                 ('missing', 'A no-author', 'skipped'),
                                                 ('denied', 'A author=Bob', 'skipped'),
                                                 ('disabled', 'A author=Alice', 'skipped'),
                                                 ('error', 'A author=Alice', 'failed'),
                                                 ('bad-plan', 'A author=Alice', 'failed'),
                                                 ('filter', 'A author=Alice', 'skipped'),
                                                 ('media', 'A author=Alice', 'skipped')])
def test_rejections_and_errors_download_zero_and_never_fall_through(h, mode, caption, expected):
    install(h, 'a', script('A', require_author=True, error=mode == 'error', bad_plan=mode == 'bad-plan'))
    install(h, 'b', script('*' if mode in ('denied', 'missing', 'error', 'bad-plan') else 'B'))
    selected = rules()
    if mode == 'denied':
        selected[0]['authors'] = ['Alice']
    if mode == 'disabled':
        for rule in selected:
            rule['enabled'] = False
    channel = save(h, {'organizer_rules': selected, **({'download_filter': "message_caption == 'never'"} if mode == 'filter' else {}),
                      **({'media_types': ['video']} if mode == 'media' else {})})
    group = album(caption)
    rt = runtime(h, group)
    if mode == 'filter':
        rt.legacy_app = SimpleNamespace(exec_filter=lambda c, m: False)
    async def run():
        job = await rt.submit_message(-100123, group[0])
        assert job['status'] == expected, job
        assert not await rt.process_pending_once()
        return job
    job = asyncio.run(run())
    assert h.downloads == []
    assert not (h.root / 'out').exists()
    assert job['kind'] == 'telegram_message'


def test_first_match_priority_and_preview_share_actual_worker_decisions(h):
    install(h, 'a', script('*'))
    install(h, 'b', script('*'))
    channel = save(h)
    before_config, before_jobs = h.config.path.read_bytes(), h.jobs.list()['total']
    message = {'chat_id': -100123, 'message_id': 10, 'caption': 'B author=Bob',
               'media': [{'id': '10', 'type': 'video', 'size': 4}]}
    status, result = h.request('POST', '/routing/preview', {'channel': channel, 'message': message})
    assert status == 200, result
    assert result['plugin_id'] == 'a'
    assert result['status'] == 'matched'
    assert len(result['trace']) == 1
    assert result['metadata']['author'] == 'Bob'
    assert h.config.path.read_bytes() == before_config
    assert h.jobs.list()['total'] == before_jobs
    assert h.downloads == []


def test_queued_selected_second_rule_survives_reorder_new_versions_and_options(h):
    """Keep the selected rule/parameters; its latest rejection forbids bytes."""
    install(h, 'a', script('A'))
    install(h, 'b', script('B'))
    channel = save(h)
    group = album('B author=Bob')
    rt = runtime(h, group)
    async def run():
        job = await rt.submit_message(-100123, group[0])
        changed = rules()[::-1]
        changed[0]['plugin_options'] = {'prefix': 'changed'}
        assert h.request('PUT', '/channels/' + channel['id'], {'organizer_rules': changed})[0] == 200
        assert h.request('PUT', '/plugins/b', {'code': script('never'), 'expected_version': 1})[0] == 200
        assert await rt.process_pending_once()
        return h.jobs.get(job['id'])
    job = asyncio.run(run())
    assert job['status'] == 'skipped', job
    assert job['plugin_id'] == 'b' and job['plugin_version'] == 2
    assert job['snapshot']['plugin_options']['prefix'] == 'B-out'
    assert h.downloads == []
    assert not (h.root / 'out/B-out').exists()
    assert not (h.root / 'out/changed').exists()


@pytest.mark.parametrize('mutation', ['disable', 'remove', 'tighten-authors', 'tighten-filter'])
def test_current_tighter_safety_policy_stops_pinned_job_before_bytes(h, mutation):
    install(h, 'a', script('A'))
    install(h, 'b', script('B'))
    channel = save(h)
    group = album('B author=Bob')
    rt = runtime(h, group)
    async def run():
        job = await rt.submit_message(-100123, group[0])
        changed = rules()
        patch = {'organizer_rules': changed}
        if mutation == 'disable': changed[1]['enabled'] = False
        if mutation == 'remove': changed.pop()
        if mutation == 'tighten-authors': changed[1]['authors'] = ['Alice']
        if mutation == 'tighten-filter':
            patch['download_filter'] = "message_caption == 'never'"
            rt.legacy_app = SimpleNamespace(exec_filter=lambda c, m: False)
        assert h.request('PUT', '/channels/' + channel['id'], patch)[0] == 200
        await rt.process_pending_once()
        return h.jobs.get(job['id'])
    job = asyncio.run(run())
    assert job['status'] == 'skipped', job
    assert h.downloads == []


def test_backfill_pins_whole_route_order_versions_options_and_author_policy(h):
    """Freeze route order/options, but resolve latest versions for this scan."""
    install(h, 'a', script('*'))
    install(h, 'b', script('*'))
    channel = save(h)
    group = album('A author=Alice')
    rt = runtime(h, group)
    status, response = h.request('POST', '/channels/' + channel['id'] + '/backfill', {'start_id': 10, 'end_id': 11, 'limit': 2})
    assert status == 202, response
    parent = response['job']
    assert [r['plugin_version'] for r in parent['snapshot']['organizer_rules']] == [1, 1]
    assert h.request('PUT', '/channels/' + channel['id'], {'organizer_rules': rules()[::-1]})[0] == 200
    assert h.request('PUT', '/plugins/a', {'code': script('never'), 'expected_version': 1})[0] == 200
    async def run():
        assert await rt.process_pending_once()
        children = [j for j in h.jobs.list()['jobs'] if j['kind'] == 'telegram_message']
        assert len(children) == 1
        assert children[0]['plugin_id'] == 'b'
        assert children[0]['plugin_version'] == 1
        trace = children[0]['payload']['decision']['trace']
        assert [(row['plugin_id'], row['plugin_version'], row['status']) for row in trace] == [
            ('a', 2, 'unmatched'), ('b', 1, 'matched')]
        assert children[0]['snapshot']['plugin_options']['prefix'] == 'B-out'
        assert await rt.process_pending_once()
        return h.jobs.get(children[0]['id'])
    job = asyncio.run(run())
    assert job['status'] == 'completed', job
    assert h.downloads == [10, 11]


def test_authorless_non_emby_rule_is_not_subject_to_a_global_author_requirement(h):
    install(h, 'a', script('A', require_author=True))
    install(h, 'b', script('B'))
    save(h)
    group = album('B authorless notes')
    rt = runtime(h, group)
    async def run():
        job = await rt.submit_message(-100123, group[0])
        assert job is not None and job['plugin_id'] == 'b'
        await rt.process_pending_once()
        assert h.jobs.get(job['id'])['status'] == 'completed'
    asyncio.run(run())
    assert h.downloads == [10, 11]


@pytest.mark.parametrize('mode', ['single', 'first_match'])
def test_backfill_cannot_broaden_pinned_authors_when_current_policy_relaxes(h, mode):
    install(h, 'a', script('A'))
    install(h, 'b', script('B'))
    selected = rules()[:1] if mode == 'single' else rules()
    selected[0]['authors'] = ['Alice']
    channel = save(h, dict(routing_mode=mode, organizer_rules=selected))
    group = album('A author=Bob')
    rt = runtime(h, group)
    status, result = h.request('POST', '/channels/' + channel['id'] + '/backfill', {'start_id': 10, 'end_id': 11, 'limit': 2})
    assert status == 202
    relaxed = copy.deepcopy(selected)
    relaxed[0]['authors'] = []
    assert h.request('PUT', '/channels/' + channel['id'], {'organizer_rules': relaxed})[0] == 200
    async def run():
        await rt.process_pending_once()
        children = [j for j in h.jobs.list()['jobs'] if j['kind'] == 'telegram_message']
        assert len(children) == 1
        assert children[0]['status'] == 'skipped'
        assert not await rt.process_pending_once()
    asyncio.run(run())
    assert h.downloads == []


def test_rule_disabled_between_album_media_stops_the_next_download(h):
    install(h, 'a', script('A'))
    install(h, 'b', script('B'))
    channel = save(h)
    group = album('B author=Bob')
    def tighten(number):
        if number == 10:
            changed = rules()
            changed[1]['enabled'] = False
            assert h.request('PUT', '/channels/' + channel['id'], {'organizer_rules': changed})[0] == 200
    rt = runtime(h, group, callback=tighten)
    async def run():
        job = await rt.submit_message(-100123, group[0])
        await rt.process_pending_once()
        assert h.jobs.get(job['id'])['status'] == 'skipped'
    asyncio.run(run())
    assert h.downloads == [10]
    assert not (h.root / 'out').exists()


def test_unsupported_matcher_and_malformed_preview_fail_without_persistence(h):
    legacy = script('A')
    legacy = legacy[legacy.index('def parse'):]
    install(h, 'a', legacy)
    before = h.config.path.read_bytes() if h.config.path.exists() else None
    status, result = h.request('POST', '/channels', dict(chat_id=-100123, routing_mode='first_match', organizer_rules=rules()[:1]))
    assert status == 400
    assert (h.config.path.read_bytes() if h.config.path.exists() else None) == before
    draft = dict(routing_mode='first_match', organizer_rules=rules()[:1])
    message = dict(chat_id=-100123, message_id=1, caption='A', media=[])
    assert h.request('POST', '/routing/preview', {'channel': draft, 'message': message})[0] == 400
    injected = copy.deepcopy(draft)
    injected['organizer_rules'][0]['plugin_version'] = 1
    assert h.request('POST', '/routing/preview', {'channel': injected, 'message': message})[0] == 400
    assert h.downloads == [] and h.jobs.list()['total'] == 0


def test_inconsistent_group_is_never_parsed_as_a_partial_album(h):
    from organizer_control.errors import UnavailableError
    install(h, 'a', script('A'))
    install(h, 'b', script('B'))
    save(h)
    group = album('A author=Alice')
    rt = runtime(h, group)
    group[1].media_group_id = 'different'
    with pytest.raises(UnavailableError):
        asyncio.run(rt.submit_message(-100123, group[0]))
    assert h.downloads == [] and h.jobs.list()['total'] == 0
