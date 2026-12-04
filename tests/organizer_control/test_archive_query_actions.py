"""Real engine + authenticated API queries and durable plugin collection actions.

All media and transport replies below are explicit synthetic fixtures. No account
session, external service or production state is mounted by these tests.
"""
import copy
import hashlib
import json
import shutil
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlencode

import pytest

from module.organizer_web import create_app
from organizer import OrganizerEngine
from organizer.packages import PackageCatalog
from organizer_control import ConfigStore, JobStore
from organizer_control.archive_actions import ACTIVE, ArchiveActions
from organizer_control.errors import RateLimitedError, NotFoundError
from organizer_control.runtime import _chat_type, _serialize_group
from organizer_control.service import ManagementService

RULE = '''
def parse(message, options):
    return {"metadata": {"title": "Synthetic", "author": "Fixture", "plot": "Archive fixture"}}

def plan(message, parsed, options):
    items = []
    for n in range(int(message["caption"])):
        items.append({"key": "work-" + str(n), "title": "作品 " + str(n), "author": "Fixture",
            "directory": "Synthetic/" + str(n), "metadata": {"score": n, "collection": "docs"},
            "files": [{"path": "clip-" + str(n) + ".mp4", "media_id": "101", "role": "video"},
                      {"path": "poster.jpg", "media_id": "102", "role": "poster"},
                      {"path": "metadata.txt", "text": "x" * 200, "role": "text"},
                      {"path": "clip-" + str(n) + ".nfo",
                       "text": "<movie><title>作品 " + str(n) + "</title><rating>4.5</rating><customrating>PG</customrating><plot>Keep &amp; intact</plot></movie>",
                       "role": "nfo"}]})
    return {"items": items}
'''
NOTES_PROVIDER = '''
def project_archive(item, source, context):
    return {"schema_version": 1, "card": {"kind": "notes", "title": item["title"]},
            "score": item.get("metadata", {}).get("score"), "collection": "docs"}

def archive_query_value(entry, key):
    if key == "score": return entry["plugin_data"].get("score")
    if key == "collection": return entry["plugin_data"].get("collection")
    if key == "even": return entry["plugin_data"].get("score", 0) % 2 == 0

def archive_batch_item(service, entry, action, cache):
    if action != "mark": raise ValueError("invalid action")
    store = service.packages.get("notes").data(service.state_dir)
    name = "receipts/" + entry["archive_id"] + ".json"
    receipt = {"archive_id": entry["archive_id"], "action": action}
    store.write_json("state", name, receipt)
    assert store.read_json("state", name) == receipt
    return {"status": "succeeded"}
'''


class World:
    def __init__(self, root):
        self.root = root
        packages = root / 'packages'
        shutil.copytree(Path(__file__).resolve().parents[2] / 'plugins/emby', packages / 'emby')
        notes = packages / 'notes'
        notes.mkdir()
        (notes / 'provider.py').write_text(NOTES_PROVIDER)
        (notes / 'manifest.json').write_text(json.dumps({
            'id': 'notes', 'name': 'Notes', 'package_version': '1.0', 'api_version': 1,
            'schema_version': 1, 'backend': 'provider.py', 'assets': {'scripts': [], 'styles': []},
            'archive_query': {
                'search_fields': [{'id': 'collection', 'label': '合集', 'type': 'text'}],
                'sorts': [{'id': 'score', 'label': '分值', 'type': 'number'}],
                'filters': [{'id': 'score', 'label': '分值范围', 'type': 'number'},
                            {'id': 'even', 'label': '偶数', 'type': 'boolean'},
                            {'id': 'collection', 'label': '合集', 'type': 'text'}],
                'actions': [{'id': 'mark', 'label': '生成插件凭据'}]}}))
        self.catalog = PackageCatalog(packages)
        self.config_path = root / 'config.yaml'
        self.config_path.write_text('web_login_secret: synthetic-fixture-only\nchat: []\n')
        self.state = root / 'control'
        self.jobs = JobStore(root / 'jobs.sqlite3', recover=False)
        self.engine = OrganizerEngine(root / 'engine', packages=self.catalog)
        for identifier, owner in [('rule-a', 'emby'), ('rule-b', 'emby'), ('note-rule', 'notes')]:
            self.engine.plugins.create(identifier, identifier, identifier + '.py', RULE, package_id=owner)
        self.calls = []
        self.runtime = SimpleNamespace(refresh_archive_reactions=self.refresh)
        self.service = ManagementService(ConfigStore(self.config_path, packages=self.catalog), self.engine,
                                         self.jobs, self.runtime, self.state)
        self.client = create_app(self.service).test_client()
        assert self.client.get('/api/organizer/archive-options').status_code == 401
        token = self.client.get('/api/organizer/status').json['csrf_token']
        response = self.client.post('/api/organizer/auth/login', json={'password': 'synthetic-fixture-only'},
                                    headers={'X-CSRF-Token': token})
        assert response.status_code == 200
        self.csrf = response.json['csrf_token']

    def add(self, rule='rule-a', count=2, *, chat=-1001234567890, message=42, kind='channel', reactions=None, size=10):
        source = {'chat_id': str(chat), 'message_id': str(message), 'chat_title': 'Synthetic source',
                  'chat_type': kind, 'caption': str(count),
                  'media': [{'id': '101', 'type': 'video', 'size': size}, {'id': '102', 'type': 'photo', 'size': 3}]}
        if reactions is not None:
            source['reaction_counts'] = reactions
        paths = {}
        for identifier, contents in [('101', b'v' * size), ('102', b'img')]:
            path = self.root / (str(message) + '-' + identifier)
            path.write_bytes(contents)
            paths[identifier] = str(path)
        output = self.root / 'library'
        result = self.engine.organize(rule, source, paths, output)
        job = self.jobs.enqueue('organize', source={k: source[k] for k in ('chat_id', 'message_id', 'chat_title', 'chat_type')},
                                snapshot={'output_dir': str(output)}, plugin_id=rule, plugin_version=result['plugin_version'])
        return self.jobs.update(job['id'], status='completed', result=result)

    def refresh(self, job_id, index):
        self.calls.append((job_id, index))
        source = self.jobs.get(job_id)['result']['source']
        return {'chat_id': int(source['chat_id']), 'message_id': int(source['message_id']), 'chat_title': 'Synthetic refreshed',
                'chat_type': source['chat_type'], 'reaction_counts': [{'emoji': '👍', 'count': 9}],
                'reaction_counts_checked_at': '2026-12-03T14:00:00+00:00'}

    def get(self, path):
        response = self.client.get('/api/organizer' + path)
        assert response.status_code == 200, response.json
        return response.json

    def post(self, path, body, *, csrf=True):
        return self.client.post('/api/organizer' + path, json=body,
                                headers={'X-CSRF-Token': self.csrf} if csrf else {})

    def preview(self, owner='emby', action='refresh_reactions'):
        return self.get('/archive-actions/preview?' + urlencode({'plugin_id': owner, 'action': action}))

    def start(self, owner='emby', action='refresh_reactions', identifier='a' * 32):
        advertised = next(x for x in self.get('/archive-options')['actions'] if x['id'] == owner + ':' + action)
        assert advertised['local_id'] == action  # Public descriptor must survive redaction.
        preview = self.preview(owner, action)
        body = {'scope': 'plugin_all', 'confirm': True, 'expected_revision': preview['expected_revision'], 'request_id': identifier}
        response = self.post('/plugin-packages/' + owner + '/archive-actions/' + action, body)
        assert response.status_code == 202, response.json
        return identifier, body

    def wait(self, identifier):
        until = time.monotonic() + 15
        while time.monotonic() < until:
            task = self.get('/archive-actions/' + identifier)['task']
            if task['status'] not in ACTIVE:
                assert task['processed'] == task['succeeded'] + task['failed'] + task['unavailable']
                return task
            time.sleep(0.03)
        raise AssertionError('collection action did not terminate')

    def close(self):
        manager = self.service._archive_actions_manager
        if manager and manager._thread:
            for task in manager.list()['tasks']:
                if task['status'] in ACTIVE:
                    manager.cancel(task['id'])
            manager._thread.join(10)
            assert not manager._thread.is_alive()


@pytest.fixture
def world(tmp_path):
    result = World(tmp_path)
    yield result
    result.close()


def rows(world, **query):
    return world.get('/archives?' + urlencode(query, doseq=True))


def test_global_combined_queries_media_bytes_rule_catalog_and_stable_identity(world):
    world.add(count=30)
    world.add('rule-b', count=2, chat=-200000, message=43, kind='group', size=50)
    before = {x['archive_id']: (x['directory'], x['deletion_revision'], x['plugin_version']) for x in rows(world)['archives']}
    result = rows(world, source_types=['channel', 'group'], plugin_ids=['emby'], rule_ids=['rule-a'], q='clip-29', search_field='filename', limit=1)
    assert result['total'] == 1 and result['unfiltered_total'] == 32
    assert result['archives'][0]['title'] == '作品 29'
    assert result['archives'][0]['media_size'] == 13  # Not the 200-byte generated sidecar.
    assert rows(world, source_types=['group'], rule_ids=['rule-a'])['total'] == 0
    assert rows(world, source_types=['group', 'channel'])['total'] == 32
    largest = rows(world, sort='media_size', direction='desc', limit=1)['archives'][0]
    assert largest['media_size'] == 53 and largest['rule_id'] == 'rule-b'
    options = world.get('/archive-options')
    assert {x['id'] for x in options['rules']} >= {'rule-a', 'rule-b', 'note-rule'}
    assert {x['plugin_id'] for x in options['rules'] if x['id'] in ('rule-a', 'rule-b')} == {'emby'}
    for entry in rows(world)['archives']:
        assert (entry['directory'], entry['deletion_revision'], entry['plugin_version']) == before[entry['archive_id']]
    assert not world.calls


def test_non_emby_namespaced_search_filters_and_cross_page_sort(world):
    world.add('note-rule', count=30, chat=10001, kind='private')
    options = world.get('/archive-options')
    assert {'notes:score', 'emby:total_reactions'} <= {x['id'] for x in options['sorts']}
    assert 'notes:mark' in {x['id'] for x in options['actions']}
    result = rows(world, q='docs', search_field='notes:collection', sort='notes:score', direction='desc', limit=5, offset=5,
                  plugin_filters=json.dumps({'notes:score': {'min': 2, 'max': 28}, 'notes:even': True, 'notes:collection': 'DOC'}))
    assert result['total'] == 14
    assert [x['plugin_data']['score'] for x in result['archives']] == [18, 16, 14, 12, 10]
    assert rows(world, q='missing', search_field='notes:collection')['total'] == 0
    assert not world.calls


def test_zero_is_distinct_from_unknown_and_unknown_last_both_directions(world):
    world.add(count=1, reactions=[])
    world.add('rule-b', count=1, message=43, reactions=[{'emoji': '👍', 'count': 2}])
    world.add('rule-a', count=1, message=44)
    for direction, expected in [('asc', [0, 2, None]), ('desc', [2, 0, None])]:
        data = rows(world, sort='emby:total_reactions', direction=direction)['archives']
        hook = world.catalog.get('emby').hooks.archive_query_value
        assert [hook(x, 'total_reactions') for x in data] == expected
    assert rows(world, plugin_filters=json.dumps({'emby:reaction_state': ['unknown']}))['total'] == 1
    assert rows(world, plugin_filters=json.dumps({'emby:total_reactions': {'max': 0}}))['total'] == 1


@pytest.mark.parametrize('query', [
    {'sort': 'emby:missing'}, {'sort': 'DROP TABLE jobs'}, {'direction': 'sideways'}, {'source_types': ['supergroup']},
    {'q': 'x' * 1025}, {'plugin_filters': '{'}, {'plugin_filters': json.dumps({'notes:score': {'min': True}})},
    {'plugin_filters': json.dumps({'notes:score': {'min': 5, 'max': 1}})},
    {'plugin_filters': json.dumps({'notes:score': {'min': 10**120}})},
    {'plugin_filters': json.dumps({'notes:even': 'true'})}, {'path': '/etc/passwd'},
])
def test_public_query_rejects_unsupported_or_unbounded_inputs_without_mutation(world, query):
    before = world.jobs.list()['total']
    response = world.client.get('/api/organizer/archives?' + urlencode(query, doseq=True))
    assert response.status_code == 400, response.json
    assert world.jobs.list()['total'] == before and not world.calls


def test_broken_capability_provider_does_not_break_core_or_other_package(world):
    world.add('note-rule')
    world.catalog.get('emby').manifest['archive_query'] = {'sorts': [{'id': 'duplicate', 'label': 'a'}, {'id': 'duplicate', 'label': 'b'}]}
    options = world.get('/archive-options')
    assert options['unavailable'][0]['plugin_id'] == 'emby'
    assert 'notes:score' in {x['id'] for x in options['sorts']}
    assert rows(world, sort='media_size')['total'] == 2


def test_batch_scope_two_emby_rules_not_page_and_no_media_or_version_changes(world):
    world.add('rule-a', count=3)
    world.add('rule-b', count=2, message=43)
    world.add('note-rule', count=2, message=44)
    before = rows(world)['archives']
    nfo_paths = set()
    for entry in before:
        if entry['plugin_id'] == 'emby':
            item = world.jobs.get(entry['job_id'])['result']['items'][entry['index']]
            nfo_files = [file for file in item['files'] if file.get('role') == 'nfo']
            assert len(nfo_files) == 1
            nfo_paths.add(nfo_files[0]['path'])
    index_path = world.root / 'library' / '.organizer' / 'index.json'
    index_before = index_path.read_bytes()
    files = {str(p): hashlib.sha256(p.read_bytes()).hexdigest()
             for p in (world.root / 'library').rglob('*') if p.is_file() and p != index_path and p.name != 'reaction-refresh.lock'}
    version = {x['id']: x['version'] for x in world.engine.plugins.list()}
    jobs_before = world.jobs.list()['total']
    assert rows(world, q='作品 0', rule_ids=['rule-a'], limit=1)['total'] == 1
    identifier, body = world.start()
    task = world.wait(identifier)
    assert task['total'] == task['processed'] == task['succeeded'] == 5 and task['status'] == 'completed'
    assert len(world.calls) == 2  # Two source messages, not five redundant network requests.
    assert 'targets' not in task
    after = rows(world)['archives']
    old = {x['archive_id']: x for x in before}
    for entry in after:
        for field in ('directory', 'plugin_version', 'archived_at', 'rule_id'):
            assert entry[field] == old[entry['archive_id']][field]
        if entry['plugin_id'] == 'emby':
            assert entry['deletion_revision'] != old[entry['archive_id']]['deletion_revision']
            assert entry['reaction_counts'] == [{'emoji': '👍', 'count': 9}]
            source = world.jobs.get(entry['job_id'])['result']['source']
            assert type(source['chat_id']) is str and type(source['message_id']) is str
            import xml.etree.ElementTree as ET
            item = world.jobs.get(entry['job_id'])['result']['items'][entry['index']]
            nfo = next(file['path'] for file in item['files'] if file.get('role') == 'nfo')
            root = ET.parse(nfo).getroot()
            assert root.findtext('rating') == '0.9'
            assert root.findtext('customrating') == 'PG'
            assert root.findtext('plot') == 'Keep & intact'
    assert world.jobs.list()['total'] == jobs_before
    assert {x['id']: x['version'] for x in world.engine.plugins.list()} == version
    after_files = {str(p): hashlib.sha256(p.read_bytes()).hexdigest()
                   for p in (world.root / 'library').rglob('*') if p.is_file() and p != index_path and p.name != 'reaction-refresh.lock'}
    assert set(after_files) == set(files)
    changed_files = {path for path, digest in files.items() if after_files[path] != digest}
    assert changed_files == nfo_paths  # Only work-owned NFO artifacts may change.
    assert index_path.read_bytes() != index_before  # The committed ledger records their new digests.
    again = world.post('/plugin-packages/emby/archive-actions/refresh_reactions', body)
    assert again.status_code == 202 and again.json['task']['id'] == identifier
    assert len(world.calls) == 2


def test_batch_nfo_partial_failure_is_visible_and_retryable_without_repeat_source_fetch(world):
    job = world.add(count=2)
    original_files = world.jobs.get(job['id'])['result']['items']
    nfos = [next(file['path'] for file in item['files'] if file.get('role') == 'nfo')
            for item in original_files]
    real_update = getattr(world.engine, 'update_archive_text', None)
    assert callable(real_update), 'candidate engine must provide committed NFO text updates'
    attempts = []

    def fail_first(output_dir, reference, item_index, *, role, transform, allow_modified=False):
        attempts.append(item_index)
        if item_index == 0:
            raise OSError('synthetic NFO/index failure')
        return real_update(output_dir, reference, item_index, role=role, transform=transform,
                           allow_modified=allow_modified)

    world.engine.update_archive_text = fail_first
    identifier, _ = world.start(identifier='1' * 32)
    task = world.wait(identifier)
    assert task['status'] == 'partial'
    assert task['succeeded'] == 1 and task['unavailable'] == 1
    assert len(world.calls) == 1  # A validated response is reused for the sibling item.
    assert attempts.count(0) == 1 and attempts.count(1) == 1
    import xml.etree.ElementTree as ET
    assert ET.parse(nfos[0]).getroot().findtext('rating') == '4.5'
    assert ET.parse(nfos[1]).getroot().findtext('rating') == '0.9'
    saved = world.jobs.get(job['id'])['result']['source']
    assert saved['reaction_counts'] == [{'emoji': '👍', 'count': 9}]

    world.engine.update_archive_text = real_update
    retry_id, _ = world.start(identifier='2' * 32)
    retried = world.wait(retry_id)
    assert retried['status'] == 'completed' and retried['succeeded'] == 2
    assert len(world.calls) == 2
    assert [ET.parse(path).getroot().findtext('rating') for path in nfos] == ['0.9', '0.9']


def test_non_emby_collection_action_writes_and_reads_its_own_receipts(world):
    world.add('note-rule')
    identifier, _ = world.start('notes', 'mark')
    assert world.wait(identifier)['succeeded'] == 2
    store = world.catalog.get('notes').data(world.state)
    for entry in rows(world)['archives']:
        assert store.read_json('state', 'receipts/' + entry['archive_id'] + '.json')['archive_id'] == entry['archive_id']
    assert not world.calls


def test_csrf_stale_scope_extra_parameters_and_unknown_actions_do_not_start(world):
    world.add(count=1)
    preview = world.preview()
    body = {'scope': 'plugin_all', 'confirm': True, 'expected_revision': preview['expected_revision'], 'request_id': 'd' * 32}
    path = '/plugin-packages/emby/archive-actions/refresh_reactions'
    assert world.post(path, body, csrf=False).status_code == 403
    assert world.post(path, {**body, 'path': '/etc/passwd'}).status_code == 400
    assert world.post(path, {**body, 'confirm': False}).status_code == 400
    world.add('rule-b', count=1, message=43)
    assert world.post(path, body).status_code == 409
    assert world.post('/plugin-packages/notes/archive-actions/refresh_reactions', body).status_code == 400
    assert world.get('/archive-actions')['tasks'] == [] and not world.calls


def test_rate_limit_retry_partial_failure_and_persisted_progress(world):
    first = world.add(count=1)
    second = world.add('rule-b', count=1, message=43)
    attempts = {}
    original = world.refresh
    def fetch(job, index):
        attempts[job] = attempts.get(job, 0) + 1
        if job == first['id'] and attempts[job] == 1:
            raise RateLimitedError('synthetic limit', 0.03)
        if job == second['id']:
            raise NotFoundError('synthetic unavailable')
        return original(job, index)
    world.runtime.refresh_archive_reactions = fetch
    identifier, _ = world.start()
    task = world.wait(identifier)
    assert task['status'] == 'partial' and task['succeeded'] == 1 and task['unavailable'] == 1
    assert attempts[first['id']] == 2 and task['errors']
    assert ArchiveActions(world.service).get(identifier)['processed'] == 2


def test_cancellation_from_another_manager_preserves_inflight_success_and_scoped_counts(world):
    world.add(count=3)
    entered, release = threading.Event(), threading.Event()
    original = world.refresh
    def blocked(job, index):
        entered.set()
        assert release.wait(5)
        return original(job, index)
    world.runtime.refresh_archive_reactions = blocked
    identifier, body = world.start()
    assert entered.wait(5)
    other = ArchiveActions(world.service)
    accepted = other.cancel(identifier)
    assert accepted['cancel_requested'] is True
    same = world.post('/plugin-packages/emby/archive-actions/refresh_reactions', body)
    assert same.status_code == 202 and same.json['task']['id'] == identifier
    release.set()
    task = world.wait(identifier)
    assert task['status'] == 'cancelled' and task['processed'] == task['succeeded'] == 1
    assert task['cancel_requested'] is True


def test_abandoned_action_is_interrupted_by_public_read_without_automatic_replay(world):
    world.add(count=1)
    manager = world.service.archive_actions
    data = {'id': 'f' * 32, 'plugin_id': 'emby', 'action': 'refresh_reactions', 'scope': 'plugin_all',
            'status': 'running', 'processed': 0, 'succeeded': 0, 'failed': 0, 'unavailable': 0, 'total': 1}
    with manager.connection() as db:
        db.execute('INSERT INTO actions VALUES(?,?,?,?,?,?)', (data['id'], 'emby', 'refresh_reactions', data['id'], 'running', json.dumps(data)))
    reread = world.get('/archive-actions/' + data['id'])['task']
    assert reread['status'] == 'interrupted' and not world.calls


def test_peer_type_metadata_roundtrip_and_no_prefix_guess(world):
    assert _chat_type(SimpleNamespace(type=SimpleNamespace(value='supergroup'))) == 'group'
    assert _chat_type(SimpleNamespace(type='ChatType.BOT')) == 'bot'
    world.add(count=1, kind='group')
    assert rows(world, source_types=['group'])['total'] == 1
    from organizer_control.archive_query import archive_metadata
    assert archive_metadata({}, {}, {}, {'chat_id': -100123})['source_type'] == 'unknown'
    assert archive_metadata({}, {}, {}, {'chat_id': 100123})['source_type'] == 'unknown'
