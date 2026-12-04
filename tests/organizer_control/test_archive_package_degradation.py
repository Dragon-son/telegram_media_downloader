"""Real archive HTTP ingress after package damage in a fresh interpreter.

Every probe clones public package code without optional rule defaults and uses
only a synthetic rule, temporary jobs/config, and locally generated text files.
The second interpreter cannot reuse healthy schema modules from preparation.
"""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from types import SimpleNamespace

import pytest


RULE = '''
def parse(message, options):
    return {"metadata": {"title": "Synthetic work", "author": "", "plot": ""}}

def plan(message, parsed, options):
    return {"items": [
        {"key": "first", "directory": "Synthetic/first",
         "metadata": {"retained": "payload", "nested": {"keep": [1, "two"]}},
         "files": [{"path": "note.txt", "text": "first", "role": "document"},
                   {"path": "work.nfo", "text": "<movie><rating>1.0</rating></movie>",
                    "role": "nfo"}]},
        {"key": "sibling", "directory": "Synthetic/sibling",
         "files": [{"path": "note.txt", "text": "sibling", "role": "document"},
                   {"path": "work.nfo", "text": "<movie><rating>1.0</rating></movie>",
                    "role": "nfo"}]}
    ]}
'''
WITNESS_RULE = '''
def parse(message, options):
    return {"metadata": {"title": "Other package", "author": "", "plot": ""}}

def plan(message, parsed, options):
    return {"items": [{"key": "witness", "directory": "Witness/work",
        "files": [{"path": "note.txt", "text": "untouched", "role": "document"}]}]}
'''
WITNESS_PROVIDER = '''
def project_archive(item, source, context):
    return {"schema_version": 1, "card": {"kind": "witness", "title": item["title"]}}
'''
PASSWORD = 'isolated-package-degradation-password'
MODES = ('healthy', 'missing_schema', 'missing_renderer', 'missing_backend', 'future_schema')
UNSUPPORTED = ('missing_schema', 'missing_backend', 'future_schema')


def _service_at(base):
    from organizer import OrganizerEngine
    from organizer.packages import PackageCatalog
    from organizer_control.config import ConfigStore
    from organizer_control.jobs import JobStore
    from organizer_control.service import ManagementService

    catalog = PackageCatalog(base / 'modules' / 'plugins')
    state = base / 'state'
    config = ConfigStore(base / 'config.yaml', packages=catalog, plugin_state_dir=state)
    jobs = JobStore(state / 'jobs.sqlite3', recover=False)
    engine = OrganizerEngine(state, packages=catalog)
    return ManagementService(config, engine, jobs, state_dir=state)


def _authenticated_client(service):
    from module.organizer_web import create_app

    client = create_app(service).test_client()
    status = client.get('/api/organizer/status')
    assert status.status_code == 200
    csrf = status.get_json()['csrf_token']
    if status.get_json()['setup_required']:
        response = client.post('/api/organizer/auth/setup', json={
            'setup_token': service.auth.bootstrap_path.read_text().strip(), 'password': PASSWORD,
        }, headers={'X-CSRF-Token': csrf})
    else:
        response = client.post('/api/organizer/auth/login', json={'password': PASSWORD},
                               headers={'X-CSRF-Token': csrf})
    assert response.status_code == 200, response.get_json()
    return client, response.get_json()['csrf_token']


def _prepare(base, mode, route, witness):
    modules = base / 'modules'
    source = Path(__file__).resolve().parents[2] / 'plugins'
    shutil.copytree(source, modules / 'plugins',
                    ignore=shutil.ignore_patterns('defaults', '__pycache__'))
    assert not list(modules.rglob('rule.py'))
    if witness:
        package = modules / 'plugins' / 'witness'
        package.mkdir()
        (package / 'provider.py').write_text(WITNESS_PROVIDER, encoding='utf-8')
        (package / 'manifest.json').write_text(json.dumps({
            'id': 'witness', 'name': 'Witness', 'package_version': '1.0.0',
            'api_version': 1, 'schema_version': 1, 'backend': 'provider.py',
            'legacy_owner': False, 'assets': {'scripts': [], 'styles': []},
        }), encoding='utf-8')
    sys.path.insert(0, str(modules))
    assert not any(name == 'plugins' or name.startswith('plugins.') for name in sys.modules)
    service = _service_at(base)
    service.engine.plugins.create('emby', 'Synthetic rule', 'synthetic.py', RULE)
    output = base / 'library'
    message = {'chat_id': -1001234567890, 'message_id': 42,
               'caption': 'Synthetic work', 'media': []}

    def publish(identifier, payload):
        result = service.engine.organize(identifier, payload, {}, output)
        row = service.jobs.enqueue('organize', source={
            'chat_id': payload['chat_id'], 'message_id': payload['message_id'],
        }, snapshot={'output_dir': str(output)}, plugin_id=identifier,
            plugin_version=result['plugin_version'])
        return service.jobs.update(row['id'], status='completed', result=result)

    job = publish('emby', message)
    if witness:
        service.engine.plugins.create('witness', 'Witness rule', 'witness.py', WITNESS_RULE)
        publish('witness', dict(message, message_id=77))
    client, _csrf = _authenticated_client(service)
    response = client.get('/api/organizer/archives')
    assert response.status_code == 200, response.get_json()
    entries = response.get_json()['archives']
    selected = next(value for value in entries if value['job_id'] == job['id'] and value['index'] == 0)
    sibling = next(value for value in entries if value['job_id'] == job['id'] and value['index'] == 1)
    assert selected['deletable'] is True
    assert selected['plugin_actions_supported'] is True
    saved = {'job_id': job['id'], 'archive_id': selected['archive_id'],
             'revision': selected['deletion_revision'], 'output': str(output),
             'directory': selected['directory'], 'sibling': sibling['directory'],
             'sibling_archive_id': sibling['archive_id'], 'prepare_pid': os.getpid(),
             'metadata': job['result']['items'][0]['metadata']}
    package = modules / 'plugins' / 'emby'
    if mode == 'missing_schema':
        (package / 'schemas' / 'archive.py').unlink()
    elif mode == 'missing_backend':
        (package / 'provider.py').unlink()
    elif mode == 'missing_renderer':
        (package / 'archive-card' / 'archive-card.js').unlink()
    elif mode == 'future_schema':
        result = service.jobs.get(job['id'])['result']
        result['items'][0]['metadata'] = dict(saved['metadata'], schema_version=99)
        saved['metadata'] = result['items'][0]['metadata']
        service.jobs.update(job['id'], result=result)
    else:
        assert mode == 'healthy'
    (base / 'selected.json').write_text(json.dumps(saved), encoding='utf-8')
    child = subprocess.run([sys.executable, str(Path(__file__)), 'child', str(base), mode, route],
                           capture_output=True, text=True, timeout=25, check=False)
    assert child.returncode == 0, child.stdout + child.stderr
    print(child.stdout.strip())


def _child(base, mode, route):
    sys.path.insert(0, str(base / 'modules'))
    assert not any(name == 'plugins' or name.startswith('plugins.') for name in sys.modules)
    service = _service_at(base)
    chosen = json.loads((base / 'selected.json').read_text())
    assert os.getpid() != chosen['prepare_pid']
    if mode == 'missing_schema':
        assert not (base / 'modules/plugins/emby/schemas/archive.py').exists()
    job = service.jobs.get(chosen['job_id'])
    engine_status = service.engine.archive_deletion_status(chosen['output'], job['result'], 0)
    calls = []

    def refresh(job_id, index):
        calls.append([job_id, index])
        return {'chat_id': -1001234567890, 'message_id': 42,
                'chat_title': 'Synthetic source', 'source_url': 'https://t.me/synthetic/42',
                'reaction_counts': [{'emoji': '👍', 'count': 2}],
                'reaction_counts_checked_at': '2026-12-02T05:00:00+00:00'}

    service.runtime = SimpleNamespace(refresh_archive_reactions=refresh)
    client, csrf = _authenticated_client(service)
    before = client.get('/api/organizer/archives')
    before_json = before.get_json()
    entries = before_json.get('archives', [])
    entry = next((value for value in entries if value['archive_id'] == chosen['archive_id']), None)
    witness = next((value for value in entries if value['plugin_id'] == 'witness'), None)
    action = client.post('/api/organizer/archive-items/' + chosen['archive_id'] + '/actions/refresh_reactions',
                         json={}, headers={'X-CSRF-Token': csrf})
    legacy_action = client.post('/api/organizer/archives/{}/0/reactions'.format(chosen['job_id']),
                                json={}, headers={'X-CSRF-Token': csrf})
    nfo_readback = {
        'selected': (Path(chosen['directory']) / 'work.nfo').read_text(),
        'sibling': (Path(chosen['sibling']) / 'work.nfo').read_text(),
        'selected_note': (Path(chosen['directory']) / 'note.txt').read_text(),
        'sibling_note': (Path(chosen['sibling']) / 'note.txt').read_text(),
    }
    endpoint = ('/api/organizer/archive-items/' + chosen['archive_id'] if route == 'stable'
                else '/api/organizer/archives/{}/0'.format(chosen['job_id']))
    refreshed = client.get('/api/organizer/archives')
    assert refreshed.status_code == 200
    refreshed_entry = next(value for value in refreshed.get_json()['archives']
                           if value['archive_id'] == chosen['archive_id'])
    current_revision = refreshed_entry['deletion_revision']
    stale_delete_status = None
    if mode not in UNSUPPORTED:
        stale_delete_status = client.delete(endpoint, json={
            'delete_files': True, 'expected_revision': chosen['revision'],
        }, headers={'X-CSRF-Token': csrf}).status_code
    deletion = client.delete(endpoint, json={
        'delete_files': True, 'expected_revision': current_revision,
    }, headers={'X-CSRF-Token': csrf})
    after = client.get('/api/organizer/archives')
    after_json = after.get_json()
    retry = client.delete(endpoint, json={
        'delete_files': True, 'expected_revision': current_revision,
    }, headers={'X-CSRF-Token': csrf})
    stored = service.jobs.get(chosen['job_id'])['result']['items'][0]
    observation = {
        'mode': mode, 'route': route, 'fresh_interpreter': True,
        'engine_deletable': engine_status.get('deletable'),
        'engine_revision_unchanged': engine_status.get('deletion_revision') == chosen['revision'],
        'list_status': before.status_code, 'list_total': before_json.get('total'),
        'entry': entry, 'saved': chosen, 'witness': witness,
        'action_status': action.status_code, 'legacy_action_status': legacy_action.status_code,
        'refresh_calls': calls, 'nfo_readback': nfo_readback,
        'current_revision': current_revision, 'stale_delete_status': stale_delete_status,
        'delete_status': deletion.status_code, 'delete_body': deletion.get_json(),
        'folder_exists_after': Path(chosen['directory']).exists(),
        'sibling_exists_after': Path(chosen['sibling']).is_dir(),
        'readback_status': after.status_code, 'readback_total': after_json.get('total'),
        'readback_ids': [value['archive_id'] for value in after_json.get('archives', [])],
        'retry_status': retry.status_code, 'retry_body': retry.get_json(),
        'stored_metadata': stored.get('metadata'), 'stored_deleted': bool(stored.get('archive_deleted')),
    }
    print(json.dumps(observation, ensure_ascii=False))


def _run_probe(tmp_path, mode, route, witness=False):
    child = subprocess.run([sys.executable, str(Path(__file__)), 'prepare', str(tmp_path), mode,
                            route, 'witness' if witness else 'alone'],
                           capture_output=True, text=True, timeout=45, check=False)
    assert child.returncode == 0, child.stdout + child.stderr
    return json.loads(child.stdout)


@pytest.mark.parametrize('mode', MODES)
@pytest.mark.parametrize('route', ('stable', 'legacy'))
def test_fresh_package_degradation_preserves_listing_and_folder_delete(tmp_path, mode, route):
    value = _run_probe(tmp_path, mode, route)
    assert value['fresh_interpreter'] is True
    assert value['engine_deletable'] is True
    assert value['engine_revision_unchanged'] is True
    assert value['list_status'] == 200, value
    assert value['list_total'] == 2
    entry, saved = value['entry'], value['saved']
    assert entry['archive_id'] == saved['archive_id']
    assert entry['deletion_revision'] == saved['revision']
    assert entry['plugin_id'] == 'emby'
    assert entry['deletable'] is True
    if mode in UNSUPPORTED:
        assert entry['plugin_actions_supported'] is False
        assert entry['plugin_data'] == saved['metadata']
        assert value['action_status'] == value['legacy_action_status'] == 409
        assert value['refresh_calls'] == []
    else:
        # Losing browser assets does not remove a working backend/schema.
        assert entry['plugin_actions_supported'] is True
        assert value['action_status'] == value['legacy_action_status'] == 200
        assert len(value['refresh_calls']) == 2
    if mode in UNSUPPORTED:
        assert value['current_revision'] == saved['revision']
        assert value['stale_delete_status'] is None
    else:
        assert value['current_revision'] != saved['revision']
        assert value['stale_delete_status'] == 409
    expected_rating = '1.0' if mode in UNSUPPORTED else '0.2'
    assert value['nfo_readback'] == {
        'selected': '<movie><rating>' + expected_rating + '</rating></movie>',
        'sibling': '<movie><rating>1.0</rating></movie>',
        'selected_note': 'first', 'sibling_note': 'sibling',
    }
    assert value['delete_status'] == 200, value
    assert value['delete_body']['deleted'] is True
    assert value['folder_exists_after'] is False
    assert value['sibling_exists_after'] is True
    assert value['readback_status'] == 200
    assert value['readback_total'] == 1
    assert value['readback_ids'] == [saved['sibling_archive_id']]
    assert value['stored_metadata'] == saved['metadata']
    assert value['stored_deleted'] is True
    assert value['retry_status'] == 200
    assert value['retry_body']['already_deleted'] is True


def test_schema_import_failure_degrades_only_its_package(tmp_path):
    value = _run_probe(tmp_path, 'missing_schema', 'stable', witness=True)
    assert value['list_status'] == 200, value
    assert value['list_total'] == 3
    assert value['entry']['plugin_actions_supported'] is False
    assert value['entry']['plugin_data'] == value['saved']['metadata']
    assert value['witness']['plugin_actions_supported'] is True
    assert value['witness']['plugin_data']['card']['kind'] == 'witness'
    assert value['witness']['deletable'] is True
    assert value['action_status'] == value['legacy_action_status'] == 409
    assert value['refresh_calls'] == []
    assert value['delete_status'] == value['readback_status'] == 200
    assert value['readback_total'] == 2
    assert value['folder_exists_after'] is False
    assert value['sibling_exists_after'] is True
    assert set(value['readback_ids']) == {
        value['saved']['sibling_archive_id'], value['witness']['archive_id'],
    }


if __name__ == '__main__':
    if sys.argv[1] == 'prepare':
        _prepare(Path(sys.argv[2]), sys.argv[3], sys.argv[4], sys.argv[5] == 'witness')
    else:
        assert sys.argv[1] == 'child'
        _child(Path(sys.argv[2]), sys.argv[3], sys.argv[4])
