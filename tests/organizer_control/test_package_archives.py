"""Package-owned archive projections, identity, actions, and settings."""
import copy
import json
import shutil
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from organizer import OrganizerEngine
from organizer.packages import PackageCatalog
from organizer_control.config import ConfigStore
from organizer_control.errors import ConflictError, NotFoundError, ValidationError
from organizer_control.jobs import JobStore
from organizer_control.service import ManagementService
from plugins.emby.migrations import migrate_archive
from plugins.emby.schemas.options import RATING_OPTIONS


EMBY_RULE = '''
def parse(message, options):
    return {"metadata": {"title": message["caption"], "author": "Emby author", "plot": "plot"}}

def plan(message, parsed, options):
    return {"items": [
        {"key": "work-1", "title": parsed["metadata"]["title"], "author": "Emby author",
         "plot": "plot", "directory": "Emby/first", "metadata": {"rating": "PG", "label": "card-v1"},
         "files": [
             {"path": "metadata.txt", "text": "first", "role": "text"},
             {"path": "movie.nfo", "text": '<movie><title>First work</title><rating>4.5</rating><customrating>PG</customrating><plot>First plot</plot></movie>', "role": "nfo"},
         ]},
        {"key": "work-2", "title": "Sibling", "author": "Emby author", "plot": "plot",
         "directory": "Emby/sibling", "files": [
             {"path": "metadata.txt", "text": "second", "role": "text"},
             {"path": "movie.nfo", "text": '<movie><title>Sibling work</title><rating>4.5</rating><customrating>PG</customrating><plot>Sibling plot</plot></movie>', "role": "nfo"},
         ]},
    ]}
'''


NOTES_RULE = '''
def parse(message, options):
    return {"metadata": {"title": "note", "author": "", "plot": ""}}

def plan(message, parsed, options):
    return {"items": [{"key": "note-1", "title": "note", "directory": "Notes/note",
        "metadata": {"note_kind": "plain"},
        "files": [{"path": "note.txt", "text": "synthetic note", "role": "document"}]}]}
'''


NOTES_PROVIDER = '''
def validate_options(options):
    if not isinstance(options, dict) or set(options) - {"prefix"}:
        raise ValueError("unsupported options")
    prefix = options.get("prefix", "")
    if not isinstance(prefix, str):
        raise ValueError("prefix must be text")
    return {"prefix": prefix}

def default_options():
    return {"prefix": "default-"}

def channel_options(channel):
    return dict(channel.get("plugin_options") or {})

def project_archive(item, source, context):
    return {"schema_version": 1, "card": {"kind": "notes", "title": item["title"]},
            "compatibility": {"title": item["title"], "author": "", "plot": "", "poster_url": None}}

def archive_action(service, job_id, index, action, body=None):
    raise ValueError("notes has no actions")
'''


@pytest.fixture
def world(tmp_path):
    package_root = tmp_path / 'packages'
    emby_source = Path(__file__).resolve().parents[2] / 'plugins' / 'emby'
    shutil.copytree(emby_source, package_root / 'emby')
    notes = package_root / 'notes'
    notes.mkdir(parents=True)
    (notes / 'provider.py').write_text(NOTES_PROVIDER, encoding='utf-8')
    (notes / 'manifest.json').write_text(json.dumps({
        'id': 'notes', 'name': 'Notes', 'package_version': '1.0.0', 'api_version': 1,
        'schema_version': 1, 'backend': 'provider.py', 'legacy_owner': False,
        'assets': {'scripts': [], 'styles': []}, 'channel_fields': [],
    }), encoding='utf-8')
    catalog = PackageCatalog(package_root)
    state = tmp_path / 'control-state'
    output = tmp_path / 'library'
    config = ConfigStore(tmp_path / 'config.yaml', packages=catalog, plugin_state_dir=state)
    jobs = JobStore(tmp_path / 'jobs.sqlite3', recover=False)
    engine = OrganizerEngine(tmp_path / 'engine-state', packages=catalog)
    if any(plugin['id'] == 'emby' for plugin in engine.plugins.list()):
        current = engine.plugins.get('emby')
        engine.plugins.update('emby', EMBY_RULE, expected_version=current['version'])
    else:
        engine.plugins.create('emby', 'Emby rule', 'emby.py', EMBY_RULE)
    engine.plugins.create('notes', 'Notes rule', 'notes.py', NOTES_RULE)
    service = ManagementService(config, engine, jobs, state_dir=state)
    return {'catalog': catalog, 'state': state, 'output': output, 'config': config,
            'jobs': jobs, 'engine': engine, 'service': service}


def completed_job(world, plugin_id, *, chat_id=-1009876543210, message_id=42,
                  group_id=None, caption='Original title'):
    message = {'chat_id': chat_id, 'chat_title': 'Source', 'message_id': message_id,
               'media_group_id': group_id, 'caption': caption, 'media': []}
    result = world['engine'].organize(plugin_id, message, {}, world['output'])
    source = {key: message[key] for key in
              ('chat_id', 'chat_title', 'message_id', 'media_group_id')}
    row = world['jobs'].enqueue('organize', source=source,
                                snapshot={'output_dir': str(world['output'])},
                                plugin_id=plugin_id, plugin_version=result.get('plugin_version'))
    return world['jobs'].update(row['id'], status='completed', result=result)


def test_second_non_emby_plugin_without_poster_is_visible_and_owned(world):
    job = completed_job(world, 'notes', chat_id=-1009876543222, message_id=77)
    listing = world['service'].archives()
    assert listing['total'] == 1
    entry = listing['archives'][0]
    assert entry['plugin_id'] == 'notes'
    assert entry['plugin_actions_supported'] is True
    assert entry['poster_url'] is None
    assert entry['plugin_data']['card']['kind'] == 'notes'
    assert entry['job_id'] == job['id']
    assert entry['deletable'] is True
    assert not Path(entry['directory']).joinpath('poster.jpg').exists()


def test_empy_archive_identity_survives_title_card_and_reaction_changes(world):
    job = completed_job(world, 'emby')
    service = world['service']
    entries = [item for item in service.archives()['archives'] if item['job_id'] == job['id']]
    first = next(item for item in entries if item['index'] == 0)
    sibling = next(item for item in entries if item['index'] == 1)
    first_nfo = Path(next(file['path'] for file in job['result']['items'][0]['files']
                          if file.get('role') == 'nfo'))
    sibling_nfo = Path(next(file['path'] for file in job['result']['items'][1]['files']
                            if file.get('role') == 'nfo'))
    first_nfo_before = first_nfo.read_bytes()
    sibling_nfo_before = sibling_nfo.read_bytes()
    package = world['catalog'].get('emby')
    original_projector = package.hooks.project_archive

    def changed_projection(item, source, context):
        value = original_projector(item, source, context)
        value['card']['title'] = 'Changed card title'
        value['compatibility']['title'] = 'Changed title'
        return value

    package.hooks.project_archive = changed_projection
    changed = next(item for item in service.archives()['archives'] if item['index'] == 0)
    assert changed['archive_id'] == first['archive_id']
    assert changed['title'] == 'Changed title'
    assert changed['deletion_revision'] == first['deletion_revision']

    service.runtime = type('Runtime', (), {'refresh_archive_reactions': staticmethod(lambda job_id, index: {
        'chat_id': -1009876543210, 'message_id': 42, 'chat_title': 'Source renamed',
        'source_url': 'https://t.me/source/42', 'reaction_counts': [{'emoji': '👍', 'count': 3}],
        'reaction_counts_checked_at': '2026-12-02T05:10:00+00:00',
    })})()
    refreshed = service.archive_action(first['archive_id'], 'refresh_reactions', {})
    assert refreshed['archive']['archive_id'] == first['archive_id']
    assert refreshed['archive']['reaction_counts'] == [{'emoji': '👍', 'count': 3}]
    latest_entries = service.archives()['archives']
    latest = next(item for item in latest_entries if item['archive_id'] == first['archive_id'])
    assert latest['deletion_revision'] != first['deletion_revision']
    assert refreshed['archive']['deletion_revision'] == latest['deletion_revision']
    first_nfo_after = first_nfo.read_bytes()
    first_nfo_xml = ET.fromstring(first_nfo_after)
    assert first_nfo_after != first_nfo_before
    assert first_nfo_xml.findtext('rating') == '0.3'
    assert first_nfo_xml.findtext('customrating') == 'PG'
    assert first_nfo_xml.findtext('title') == 'First work'
    assert sibling_nfo.read_bytes() == sibling_nfo_before
    assert world['jobs'].get(job['id'])['result']['source']['reaction_counts'][0]['count'] == 3
    with pytest.raises(ConflictError):
        service.delete_archive_item(first['archive_id'], {
            'delete_files': True, 'expected_revision': first['deletion_revision']})
    assert Path(first['directory']).is_dir()
    deleted = service.delete_archive_item(latest['archive_id'], {
        'delete_files': True, 'expected_revision': latest['deletion_revision']})
    assert deleted['deleted'] is True
    assert not Path(first['directory']).exists()
    assert Path(sibling['directory']).is_dir()


def test_legacy_archive_schema_migrates_without_mutating_input_and_future_fails_closed():
    old = {'rating': 'PG', 'nested': {'keep': [1, 'two']}}
    before = copy.deepcopy(old)
    migrated = migrate_archive(old)
    assert migrated['schema_version'] == 1
    assert migrated['rating'] == 'PG'
    assert migrated['nested'] == old['nested']
    assert old == before
    assert migrate_archive(None) == {'schema_version': 1}
    assert migrate_archive({}) == {'schema_version': 1}
    with pytest.raises(ValueError):
        migrate_archive({'schema_version': 99, 'keep': True})


@pytest.mark.parametrize('delete_route', ['stable', 'legacy'])
def test_unknown_card_schema_preserves_identity_and_does_not_block_folder_delete(world, delete_route):
    job = completed_job(world, 'emby', chat_id=-1009876543233, message_id=88)
    original = next(item for item in world['service'].archives()['archives']
                    if item['job_id'] == job['id'] and item['index'] == 0)
    result = world['jobs'].get(job['id'])['result']
    result['items'][0]['metadata'] = {'schema_version': 99, 'retained': 'legacy payload'}
    world['jobs'].update(job['id'], result=result)
    entry = next(item for item in world['service'].archives()['archives'] if item['job_id'] == job['id'] and item['index'] == 0)
    assert entry['plugin_data'] == {'schema_version': 99, 'retained': 'legacy payload'}
    assert entry['plugin_actions_supported'] is False
    assert entry['archive_id'] == original['archive_id']
    assert entry['deletion_revision'] == original['deletion_revision']
    assert entry['deletable'] is True
    with pytest.raises(ConflictError):
        world['service'].archive_action(entry['archive_id'], 'refresh_reactions', {})
    spec = {'delete_files': True, 'expected_revision': original['deletion_revision']}
    if delete_route == 'stable':
        receipt = world['service'].delete_archive_item(entry['archive_id'], spec)
    else:
        receipt = world['service'].delete_archive(job['id'], 0, spec)
    assert receipt['deleted'] is True
    assert not Path(entry['directory']).exists()
    assert Path(result['items'][1]['directory']).is_dir()
    assert world['jobs'].get(job['id'])['result']['items'][0]['metadata'] == result['items'][0]['metadata']


@pytest.mark.parametrize('delete_route', ['stable', 'legacy'])
def test_unknown_card_schema_delete_commit_is_retryable_after_sql_failure(world, monkeypatch, delete_route):
    job = completed_job(world, 'emby', chat_id=-1009876543255, message_id=111)
    result = world['jobs'].get(job['id'])['result']
    result['items'][0]['metadata'] = {'schema_version': 99, 'retained': True}
    world['jobs'].update(job['id'], result=result)
    entry = next(item for item in world['service'].archives()['archives'] if item['index'] == 0)
    spec = {'delete_files': True, 'expected_revision': entry['deletion_revision']}
    original_mark = world['jobs'].mark_archive_deleted

    def interrupted_mark(*args, **kwargs):
        raise OSError('isolated SQL interruption after filesystem commit')

    def remove():
        if delete_route == 'stable':
            return world['service'].delete_archive_item(entry['archive_id'], spec)
        return world['service'].delete_archive(job['id'], 0, spec)

    monkeypatch.setattr(world['jobs'], 'mark_archive_deleted', interrupted_mark)
    with pytest.raises(OSError):
        remove()
    assert not Path(entry['directory']).exists()
    monkeypatch.setattr(world['jobs'], 'mark_archive_deleted', original_mark)
    receipt = remove()
    assert receipt['already_deleted'] is True
    marked = world['jobs'].get(job['id'])['result']['items'][0]
    assert isinstance(marked['archive_deleted'], str) and marked['archive_deleted']
    assert marked['deletion_revision'] == spec['expected_revision']
    assert world['service'].archives()['total'] == 1


def test_package_projection_owns_source_display_but_cannot_override_host_identity(world):
    job = completed_job(world, 'emby', chat_id=-1009876543266, message_id=122)
    result = world['jobs'].get(job['id'])['result']
    result['source'].update(reaction_counts=[{'emoji': '👍', 'count': 4}],
                            reaction_counts_checked_at='2026-12-02T05:10:00+00:00')
    world['jobs'].update(job['id'], result=result)
    first = next(item for item in world['service'].archives()['archives'] if item['index'] == 0)
    assert first['plugin_data']['compatibility']['reaction_counts'] == [{'emoji': '👍', 'count': 4}]
    package = world['catalog'].get('emby')
    original = package.hooks.project_archive

    def custom_projection(item, source, context):
        projection = original(item, source, context)
        projection['compatibility'].update(source_chat_title='Package-specific source label',
                                            custom_display={'variant': 'own-format'},
                                            archive_id='forged', plugin_id='notes',
                                            job_id='forged', index=99, deletable=False,
                                            deletion_revision='b' * 64)
        return projection

    package.hooks.project_archive = custom_projection
    changed = next(item for item in world['service'].archives()['archives'] if item['index'] == 0)
    assert changed['source_chat_title'] == 'Package-specific source label'
    assert changed['custom_display'] == {'variant': 'own-format'}
    for field in ('archive_id', 'plugin_id', 'job_id', 'index', 'deletable', 'deletion_revision'):
        assert changed[field] == first[field]


def test_stable_delete_wrapper_protects_sibling_and_rejects_paths(world):
    completed_job(world, 'emby', chat_id=-1009876543244, message_id=99)
    entries = [item for item in world['service'].archives()['archives'] if item['plugin_id'] == 'emby']
    selected = next(item for item in entries if item['index'] == 0)
    sibling = next(item for item in entries if item['index'] == 1)
    with pytest.raises(ValidationError):
        world['service'].delete_archive_item(selected['archive_id'], {
            'delete_files': True, 'expected_revision': selected['deletion_revision'],
            'path': str(Path(selected['directory']).parent)})
    removed = world['service'].delete_archive_item(selected['archive_id'], {
        'delete_files': True, 'expected_revision': selected['deletion_revision']})
    assert removed['deleted'] is True
    assert not Path(selected['directory']).exists()
    assert Path(sibling['directory']).is_dir()
    remaining = world['service'].archives()['archives']
    assert any(item['archive_id'] == sibling['archive_id'] for item in remaining)


def archive_client(service):
    from module.organizer_web import create_app

    client = create_app(service).test_client()
    csrf = client.get('/api/organizer/status').get_json()['csrf_token']
    response = client.post('/api/organizer/auth/setup', json={
        'setup_token': service.auth.bootstrap_path.read_text().strip(),
        'password': 'isolated-package-archive-password',
    }, headers={'X-CSRF-Token': csrf})
    assert response.status_code == 200, response.get_json()
    return client, response.get_json()['csrf_token']


@pytest.mark.parametrize('delete_route', ['stable', 'legacy'])
def test_generic_delete_never_loads_archive_projection(world, monkeypatch, delete_route):
    job = completed_job(world, 'emby')
    entry = next(value for value in world['service'].archives()['archives'] if value['index'] == 0)
    attempts = []

    def unavailable_projection(*args, **kwargs):
        attempts.append(True)
        raise AssertionError('generic folder deletion must not load card projection')

    monkeypatch.setattr(world['service'], '_project_archive', unavailable_projection)
    client, csrf = archive_client(world['service'])
    endpoint = ('/api/organizer/archive-items/' + entry['archive_id'] if delete_route == 'stable'
                else '/api/organizer/archives/{}/0'.format(job['id']))
    response = client.delete(endpoint, json={
        'delete_files': True, 'expected_revision': entry['deletion_revision'],
    }, headers={'X-CSRF-Token': csrf})
    assert response.status_code == 200, response.get_json()
    assert response.get_json()['deleted'] is True
    assert attempts == []
    assert not Path(entry['directory']).exists()
    assert Path(job['result']['items'][1]['directory']).is_dir()


@pytest.mark.parametrize('import_error', [ImportError, ModuleNotFoundError])
def test_display_import_errors_preserve_bounded_raw_data(world, monkeypatch, import_error):
    job = completed_job(world, 'emby')
    result = world['jobs'].get(job['id'])['result']
    result['items'][0]['metadata'] = {
        'retained': 'payload', 'long': 'x' * 70000, 'rows': list(range(600)),
        'token': 'must-not-be-exposed', 'path': '/synthetic/private/path',
    }
    world['jobs'].update(job['id'], result=result)
    original = next(value for value in world['service'].archives()['archives'] if value['index'] == 0)

    def unavailable_projection(*args, **kwargs):
        raise import_error('synthetic optional display dependency is missing')

    monkeypatch.setattr(world['service'], '_project_archive', unavailable_projection)
    client, csrf = archive_client(world['service'])
    response = client.get('/api/organizer/archives')
    assert response.status_code == 200, response.get_json()
    entry = next(value for value in response.get_json()['archives'] if value['index'] == 0)
    assert entry['archive_id'] == original['archive_id']
    assert entry['deletion_revision'] == original['deletion_revision']
    assert entry['plugin_actions_supported'] is False
    assert entry['deletable'] is True
    # The generic card bound is followed by the existing public sanitizer's
    # 8000-character string limit; neither may mutate the persisted raw metadata.
    assert world['service']._safe_archive_value(result['items'][0]['metadata'])['long'] == 'x' * 65536
    assert entry['plugin_data'] == {
        'retained': 'payload', 'long': 'x' * 8000, 'rows': list(range(512)),
    }
    action = client.post('/api/organizer/archive-items/' + entry['archive_id'] + '/actions/refresh_reactions',
                         json={}, headers={'X-CSRF-Token': csrf})
    assert action.status_code == 409, action.get_json()
    assert world['jobs'].get(job['id'])['result']['items'][0]['metadata'] == result['items'][0]['metadata']


@pytest.mark.parametrize('owner_source, reported_owner', [
    ('result', 'missing-owner'), ('result', '../emby'), ('result', None),
    ('result', ''), ('result', 7), ('job', 'missing-owner'),
    ('job', '../emby'), ('job', ''),
])
@pytest.mark.parametrize('delete_route', ['stable', 'legacy'])
def test_explicit_unknown_or_malformed_legacy_owner_never_falls_back(
        world, owner_source, reported_owner, delete_route):
    directory = world['output'] / 'legacy-explicit-owner'
    directory.mkdir(parents=True)
    poster = directory / 'poster.jpg'
    poster.write_bytes(b'legacy-poster')
    item = {'title': 'Legacy explicit owner', 'directory': str(directory),
            'poster': str(poster), 'metadata': {'retained': 'legacy payload'}}
    (directory / 'manifest.json').write_text(json.dumps(item), encoding='utf-8')
    result = {'items': [item]}
    if owner_source == 'result':
        result['plugin_id'] = reported_owner
    row = world['jobs'].enqueue('organize', snapshot={'output_dir': str(world['output'])},
                                **({'plugin_id': reported_owner} if owner_source == 'job' else {}))
    job = world['jobs'].update(row['id'], status='completed', result=result)
    client, csrf = archive_client(world['service'])
    response = client.get('/api/organizer/archives')
    assert response.status_code == 200, response.get_json()
    assert response.get_json()['total'] == 1
    entry = response.get_json()['archives'][0]
    assert entry['plugin_id'] is None
    assert entry['plugin_actions_supported'] is False
    assert entry['plugin_data'] == {'retained': 'legacy payload'}
    assert entry['deletable'] is False
    assert entry['deletion_revision'] is None
    endpoint = ('/api/organizer/archive-items/' + entry['archive_id'] if delete_route == 'stable'
                else '/api/organizer/archives/{}/0'.format(job['id']))
    deletion = client.delete(endpoint, json={'delete_files': True, 'expected_revision': 'a' * 64},
                             headers={'X-CSRF-Token': csrf})
    assert deletion.status_code == 409, deletion.get_json()
    action = client.post('/api/organizer/archive-items/' + entry['archive_id'] + '/actions/refresh_reactions',
                         json={}, headers={'X-CSRF-Token': csrf})
    assert action.status_code == 409, action.get_json()
    assert directory.is_dir()
    assert poster.read_bytes() == b'legacy-poster'
    assert world['jobs'].get(job['id'])['result'] == result
    if owner_source == 'job':
        assert world['jobs'].get(job['id'])['plugin_id'] == reported_owner
        assert 'plugin_id' not in result
    assert client.get('/api/organizer/archives').get_json()['total'] == 1


def test_plugin_settings_default_validation_revision_and_idempotent_preservation(world):
    service, catalog, state = world['service'], world['catalog'], world['state']
    initial = service.plugin_settings('emby')
    assert initial['options'] == {'rating': ''}
    stored = catalog.get('emby').data(state).read_json('settings', 'options.json')
    assert stored == {'rating': ''}
    saved = service.save_plugin_settings('emby', {
        'options': {'rating': 'PG-13'}, 'expected_revision': initial['revision']})
    assert saved['options'] == {'rating': 'PG-13'}
    path_value = catalog.get('emby').data(state).read_json('settings', 'options.json')
    assert path_value == {'rating': 'PG-13'}
    again = service.save_plugin_settings('emby', {
        'options': {'rating': 'PG-13'}, 'expected_revision': saved['revision']})
    assert again == saved
    with pytest.raises(ValidationError):
        service.save_plugin_settings('emby', {
            'options': {'rating': 'not-a-rating'}, 'expected_revision': saved['revision']})
    with pytest.raises(ConflictError):
        service.save_plugin_settings('emby', {
            'options': {'rating': 'R'}, 'expected_revision': initial['revision']})
    assert service.plugin_settings('emby') == saved
    assert RATING_OPTIONS == ('', 'G', 'PG', 'PG-13', 'R', 'NC-17', 'TV-Y', 'TV-Y7',
                              'TV-G', 'TV-PG', 'TV-14', 'TV-MA')
