"""Rules share a trusted package without sharing execution/archive identity."""
import copy
import hashlib
import json
from pathlib import Path

import pytest

from organizer import OrganizerEngine
from organizer.errors import OrganizerError, VersionConflictError
from organizer.packages import PackageCatalog
from organizer_control.errors import ValidationError
from organizer_control.plugin_options import channel_options, fields
from organizer_control.routing import freeze
from module.organizer_web import create_app
from test_package_archives import world, completed_job, EMBY_RULE, NOTES_RULE


def create(world, identifier, owner=None, code=EMBY_RULE):
    arguments = {'package_id': owner} if owner else {}
    return world['engine'].plugins.create(identifier, identifier, identifier + '.py', code, **arguments)


def entries(world, job):
    return [item for item in world['service'].archives()['archives'] if item['job_id'] == job['id']]


def test_attaching_owner_restores_old_archive_without_changing_id_paths_jobs_or_versions(world):
    saved = create(world, 'catalog-one')
    job = completed_job(world, 'catalog-one')
    engine, service = world['engine'], world['service']
    before = entries(world, job)
    assert all(item['plugin_id'] is None and not item['plugin_actions_supported'] for item in before)
    immutable = Path(engine.state_dir) / 'data/plugins/catalog-one/state/versions/1.json'
    original_version = immutable.read_bytes()
    original_job = copy.deepcopy(world['jobs'].get(job['id']))
    index = world['output'] / '.organizer/index.json'
    original_index = index.read_bytes()
    revision = engine.archive_deletion_status(world['output'], job['result'], 0)['deletion_revision']
    bound = service.update_plugin('catalog-one', {'code': saved['code'], 'package_id': 'emby', 'expected_version': 1})
    assert (bound['id'], bound['package_id'], bound['version']) == ('catalog-one', 'emby', 2)
    after = entries(world, job)
    assert [item['archive_id'] for item in after] == [item['archive_id'] for item in before]
    assert [item['directory'] for item in after] == [item['directory'] for item in before]
    assert all(item['plugin_id'] == 'emby' and item['rule_id'] == 'catalog-one' for item in after)
    assert all(item['plugin_version'] == 1 and item['rule_name'] == 'catalog-one' for item in after)
    assert all(item['plugin_actions_supported'] and item['plugin_data']['card']['kind'] == 'emby' for item in after)
    assert after[0]['deletion_revision'] == revision
    assert immutable.read_bytes() == original_version
    assert index.read_bytes() == original_index
    assert world['jobs'].get(job['id']) == original_job
    assert world['jobs'].list()['total'] == 1


def test_two_rules_share_emby_but_keep_distinct_archives_versions_options_and_pins(world):
    create(world, 'catalog-a', 'emby')
    create(world, 'catalog-b', 'emby')
    a = completed_job(world, 'catalog-a')
    b = completed_job(world, 'catalog-b')
    all_entries = world['service'].archives()['archives']
    assert len(all_entries) == 4
    assert len({item['archive_id'] for item in all_entries}) == 4
    assert {item['plugin_id'] for item in all_entries} == {'emby'}
    assert {item['rule_id'] for item in all_entries} == {'catalog-a', 'catalog-b'}
    assert len({item['directory'] for item in all_entries}) == 4
    catalog = world['engine'].packages
    assert fields('catalog-a', catalog) == fields('emby', catalog)
    assert channel_options({'organizer': 'catalog-b', 'plugin_options': {'rating': 'PG'}}, catalog, world['state']) == {'rating': 'PG'}
    with pytest.raises(ValidationError):
        channel_options({'organizer': 'catalog-b', 'plugin_options': {'rating': 'invalid'}}, catalog)
    policy = freeze({'organizer': 'catalog-a', 'plugin_options': {'rating': 'PG'}}, world['engine'], catalog)
    world['engine'].plugins.update('catalog-a', EMBY_RULE.replace('Emby author', 'Updated author'), expected_version=1)
    assert world['engine'].plugins.get('catalog-b')['version'] == 1
    assert freeze(policy, world['engine'], catalog)['organizer_rules'][0]['plugin_version'] == 1
    assert entries(world, a)[0]['plugin_version'] == entries(world, b)[0]['plugin_version'] == 1


def test_other_package_is_not_redirected_to_emby_and_catalog_state_is_isolated(world, tmp_path):
    create(world, 'custom-notes', 'notes', NOTES_RULE)
    job = completed_job(world, 'custom-notes')
    entry = entries(world, job)[0]
    assert entry['plugin_id'] == 'notes'
    assert entry['plugin_data']['card']['kind'] == 'notes'
    assert entry['poster_url'] is None
    other = OrganizerEngine(tmp_path / 'other-state', packages=world['catalog'])
    other.plugins.create('custom-notes', 'another', 'another.py', NOTES_RULE, package_id='emby')
    assert other.packages.rule_owner('custom-notes') == 'emby'
    assert world['engine'].packages.rule_owner('custom-notes') == 'notes'


@pytest.mark.parametrize('bad', ['missing', '../emby', '', 7, True, {}, []])
def test_bad_package_assignment_never_registers_a_rule(world, bad):
    with pytest.raises((OrganizerError, TypeError)):
        world['engine'].plugins.create('bad-owner', 'bad', 'bad.py', EMBY_RULE, package_id=bad)
    assert 'bad-owner' not in {item['id'] for item in world['engine'].plugins.list()}


@pytest.mark.parametrize('replacement', [None, 'notes', 'missing', '../emby'])
def test_bound_ownership_cannot_be_cleared_or_reassigned(world, replacement):
    saved = create(world, 'bound', 'emby')
    version = Path(world['engine'].state_dir) / 'data/plugins/bound/state/versions/1.json'
    original = version.read_bytes()
    with pytest.raises(OrganizerError):
        world['engine'].plugins.update('bound', saved['code'], expected_version=1, package_id=replacement)
    assert world['engine'].plugins.get('bound')['version'] == 1
    assert world['engine'].plugins.get('bound')['package_id'] == 'emby'
    assert version.read_bytes() == original
    assert list(version.parent.iterdir()) == [version]


def test_explicit_wrong_or_malformed_frozen_owner_remains_unknown(world):
    create(world, 'bound', 'emby')
    catalog = world['engine'].packages
    assert catalog.owner({'plugin_id': 'bound'}) == 'emby'
    for payload in [{'plugin_id': 'bound', 'package_id': 'notes'}, {'plugin_id': 'bound', 'package_id': None},
                    {'plugin_id': 'missing', 'package_id': 'emby'}, {'plugin_id': '../bad'},
                    {'package_id': 'emby'}]:
        assert catalog.owner(payload) is None
    assert catalog.owner({'plugin_id': 'bound'}, resolve_rules=False) is None


def test_old_unbound_pinned_execution_never_gains_new_package_defaults(world):
    code = EMBY_RULE.replace('message["caption"]', 'options.get("rating", "ABSENT")')
    saved = create(world, 'pinned', code=code)
    engine = world['engine']
    message = {'chat_id': 123, 'message_id': 1, 'caption': 'ignored', 'media': []}
    before = engine.plugins.resolve('pinned', 1)
    assert engine.preview('pinned', message)['metadata']['title'] == 'ABSENT'
    engine.plugins.update('pinned', code, expected_version=1, package_id='emby')
    assert engine.plugins.resolve('pinned', 1) == before
    assert engine.preview('pinned', message, {'plugin_version': 1})['metadata']['title'] == 'ABSENT'
    assert engine.preview('pinned', message)['metadata']['title'] == ''
    assert engine.preview('pinned', message)['package_id'] == 'emby'
    with pytest.raises((OrganizerError, ValidationError)):
        engine.preview('pinned', message, {'rating': 'invalid'})
    assert engine.plugins.resolve('pinned', 1)['code'] == saved['code']


def test_binding_and_rollback_keep_old_archive_and_generic_folder_delete(world):
    saved = create(world, 'old-rule')
    job = completed_job(world, 'old-rule')
    engine, service = world['engine'], world['service']
    original = entries(world, job)[0]['archive_id']
    engine.plugins.update('old-rule', saved['code'], expected_version=1, package_id='emby')
    engine.plugins.rollback('old-rule', 1)
    assert engine.plugins.get('old-rule')['package_id'] == 'emby'
    first, sibling = entries(world, job)
    assert first['archive_id'] == original
    result = service.delete_archive_item(original, {'delete_files': True, 'expected_revision': first['deletion_revision']})
    assert result['deleted'] is True
    assert Path(sibling['directory']).is_dir()
    assert not Path(first['directory']).exists()


def test_authenticated_http_binding_is_version_guarded_read_back_and_does_not_requeue(world):
    app = create_app(world['service'])
    client = app.test_client()
    prefix = '/api/organizer'
    csrf = client.get(prefix + '/status').get_json()['csrf_token']
    token = (world['state'] / 'bootstrap.token').read_text().strip()
    response = client.post(prefix + '/auth/setup', json={'setup_token': token, 'password': 'synthetic-binding-password'}, headers={'X-CSRF-Token': csrf})
    assert response.status_code == 200
    csrf = response.get_json()['csrf_token']
    headers = {'X-CSRF-Token': csrf}
    spec = {'id': 'http-rule', 'name': 'HTTP rule', 'filename': 'http_rule.py', 'code': EMBY_RULE}
    assert client.post(prefix + '/plugins', json=spec, headers=headers).status_code == 201
    job = completed_job(world, 'http-rule')
    before = world['jobs'].get(job['id'])
    update = {'code': EMBY_RULE, 'package_id': 'emby', 'expected_version': 1}
    assert client.put(prefix + '/plugins/http-rule', json=update).status_code == 403
    assert client.put(prefix + '/plugins/http-rule', json=dict(update, expected_version=999), headers=headers).status_code == 409
    response = client.put(prefix + '/plugins/http-rule', json=update, headers=headers)
    assert response.status_code == 200, response.get_json()
    saved = client.get(prefix + '/plugins/http-rule').get_json()['plugin']
    assert (saved['id'], saved['package_id'], saved['version']) == ('http-rule', 'emby', 2)
    listing = client.get(prefix + '/archives').get_json()
    assert all(item['plugin_id'] == 'emby' and item['rule_id'] == 'http-rule' for item in listing['archives'])
    assert world['jobs'].get(job['id']) == before
    assert world['jobs'].list()['total'] == 1
