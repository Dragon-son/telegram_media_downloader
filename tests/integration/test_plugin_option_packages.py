"""Provider-neutral options, migration aliases and pinned-policy acceptance."""
import copy
import json
from pathlib import Path

import pytest

from organizer import OrganizerEngine
from organizer.errors import OrganizerError
from organizer.packages import PackageCatalog
from organizer_control.config import ConfigStore
from organizer_control.errors import ValidationError
from organizer_control.jobs import JobStore
from organizer_control.plugin_options import bounded_options, canonical_policy, channel_options
from organizer_control.runtime import TelegramRuntime, _job_options, _preview_options, _safe_policy
from organizer_control.service import ManagementService


BACKEND = '''
def validate_options(options):
    if not isinstance(options, dict) or set(options) - {'prefix'}:
        raise ValueError('unsupported notes options')
    prefix = options.get('prefix', '')
    if not isinstance(prefix, str) or len(prefix) > 40:
        raise ValueError('prefix must be bounded text')
    return {'prefix': prefix}

def channel_options(channel):
    options = dict(channel.get('plugin_options') or {})
    if 'prefix' not in options and 'note_prefix' in channel:
        options['prefix'] = channel['note_prefix']
    return validate_options(options)
'''

RULE = '''
def parse(message, options):
    return {'metadata': {'title': options.get('prefix', '') + 'note', 'author': '', 'plot': ''}}

def plan(message, parsed, options):
    return {'items': [{'key': 'text', 'directory': 'notes/entry', 'files': [{'path': 'note.txt', 'text': 'safe notes', 'role': 'document'}]}]}
'''


@pytest.fixture
def notes(tmp_path):
    root = tmp_path / 'packages'
    package = root / 'notes'
    package.mkdir(parents=True)
    (package / 'provider.py').write_text(BACKEND, encoding='utf-8')
    (package / 'manifest.json').write_text(json.dumps({
        'id': 'notes', 'name': 'Notes provider', 'package_version': '1.0.0',
        'api_version': 1, 'schema_version': 1, 'backend': 'provider.py',
        'legacy_owner': False, 'assets': {'scripts': [], 'styles': []},
        'capabilities': ['rule_editor'],
        'channel_fields': [{'key': 'prefix', 'legacy_key': 'note_prefix', 'type': 'text',
                            'label': 'Note prefix', 'default': ''}],
    }), encoding='utf-8')
    catalog = PackageCatalog(root)
    state = tmp_path / 'state'
    config = ConfigStore(tmp_path / 'config.yaml', packages=catalog, plugin_state_dir=state)
    return catalog, state, config


def test_second_package_owns_channel_options_without_host_branches(notes):
    catalog, state, config = notes
    channel = config.save_channel({'chat_id': '@synthetic_notes', 'organizer': 'notes',
                                   'plugin_options': {'prefix': 'custom-'}})
    assert channel['plugin_options'] == {'prefix': 'custom-'}
    assert channel['note_prefix'] == 'custom-'
    reopened = ConfigStore(config.path, packages=catalog, plugin_state_dir=state)
    assert reopened.channels()[0]['plugin_options'] == {'prefix': 'custom-'}
    before = config.path.read_bytes()
    with pytest.raises(ValidationError):
        config.save_channel({'plugin_options': {'unknown': True}}, channel['id'])
    assert config.path.read_bytes() == before
    with pytest.raises(ValidationError):
        config.save_channel({'note_prefix': 17}, channel['id'])
    assert config.path.read_bytes() == before


def test_legacy_alias_migrates_but_conflicting_alias_cannot_overwrite_canonical(notes):
    catalog, state, config = notes
    config.path.write_text('chat:\n  - id: synthetic_legacy\n    chat_id: "@legacy_notes"\n    organizer: notes\n    note_prefix: old-\n', encoding='utf-8')
    legacy = config.channels()[0]
    assert legacy['plugin_options'] == {'prefix': 'old-'}
    saved = config.save_channel({'title': 'renamed'}, legacy['id'])
    assert saved['plugin_options'] == {'prefix': 'old-'}
    with pytest.raises(ValidationError):
        config.save_channel({'note_prefix': 'one', 'plugin_options': {'prefix': 'two'}}, saved['id'])
    assert config.channels()[0]['plugin_options'] == {'prefix': 'old-'}


def test_package_settings_used_for_new_policy_but_never_reloaded_for_queued_job(notes):
    catalog, state, config = notes
    data = catalog.get('notes').data(state)
    data.ensure()
    data.write_json('settings', 'options.json', {'prefix': 'before-'})
    channel = config.save_channel({'chat_id': '@defaults_notes', 'organizer': 'notes'})
    assert channel['plugin_options'] == {'prefix': 'before-'}
    pinned = _safe_policy(channel, catalog)
    data.write_json('settings', 'options.json', {'prefix': 'after-'})
    assert config.channels()[0]['plugin_options'] == {'prefix': 'after-'}
    job = {'plugin_id': 'notes', 'snapshot': pinned}
    assert _job_options(job, catalog) == {'prefix': 'before-'}
    execution = _preview_options({'media': [{'id': '1'}]}, 3, _job_options(job, catalog))
    assert execution['prefix'] == 'before-'
    assert execution['plugin_version'] == 3
    assert execution['expected_media_ids'] == ['1']
    assert execution['expected_media_count'] == 1


def test_legacy_pinned_policy_can_be_read_without_rewriting_snapshot(notes):
    catalog, _, _ = notes
    old = {'organizer': 'notes', 'note_prefix': 'pinned-', 'output_dir': '/synthetic/library'}
    before = copy.deepcopy(old)
    new = {'organizer': 'notes', 'plugin_options': {'prefix': 'pinned-'},
           'note_prefix': 'pinned-', 'output_dir': '/synthetic/library'}
    assert canonical_policy(old, catalog) == canonical_policy(new, catalog)
    assert _job_options({'plugin_id': 'notes', 'snapshot': old}, catalog) == {'prefix': 'pinned-'}
    assert old == before


def test_equivalent_legacy_snapshot_does_not_create_a_new_source_revision(notes):
    catalog, state, config = notes
    engine = OrganizerEngine(state, packages=catalog)
    jobs = JobStore(state / 'jobs.sqlite3')
    service = ManagementService(config, engine, jobs, state_dir=state)
    runtime = TelegramRuntime(service, None)
    old = {'organizer': 'notes', 'note_prefix': 'same-', 'output_dir': str(state / 'archive')}
    source = {'chat_id': -1001234567890, 'message_id': 8, 'media_group_id': None}
    message = {**source, 'caption': 'synthetic', 'media': []}
    original = jobs.enqueue('telegram_message', channel_id='synthetic-channel',
                            plugin_id='notes', plugin_version=1, snapshot=old,
                            source=source, payload={'message': message})
    record = {'kind': 'telegram_message', 'channel_id': 'synthetic-channel',
              'plugin_id': 'notes', 'plugin_version': 1, 'snapshot': {**old, 'plugin_options': {'prefix': 'same-'}},
              'source': source, 'payload': {'message': message}, 'status': 'queued'}
    updated = runtime._source_revision(record)
    assert updated['dedupe_key'] == original['dedupe_key']
    assert 'source_key' not in updated


def test_package_validator_is_enforced_at_engine_public_preview(notes):
    catalog, state, _ = notes
    engine = OrganizerEngine(state, packages=catalog)
    engine.plugins.create('notes', 'Notes rule', 'notes.py', RULE)
    message = {'chat_id': 123, 'message_id': 1, 'caption': 'note', 'media': []}
    preview = engine.preview('notes', message, {'prefix': 'owned-'})
    assert preview['metadata']['title'] == 'owned-note'
    with pytest.raises(OrganizerError):
        engine.preview('notes', message, {'prefix': 13})
    with pytest.raises(OrganizerError):
        engine.preview('notes', message, {'unknown': 'not-declared'})


@pytest.mark.parametrize('value', [
    {'plugin_version': 99}, {'expected_media_ids': []}, {'authors': ['unsafe']},
    {'password': 'never-transport'}, {'api_hash': 'never-transport'},
    {'bad/key': True}, {'prefix': float('nan')}, {'prefix': object()},
])
def test_config_options_cannot_replace_host_safety_or_smuggle_credentials(value):
    with pytest.raises(ValidationError):
        bounded_options(value)


def test_bounded_options_normalizes_yaml_scalars_before_engine_transport():
    from ruamel.yaml import YAML

    yaml = YAML()
    yaml.preserve_quotes = True
    value = yaml.load("prefix: ''\nnested:\n  empty: ''\n  count: 7\n")
    clean = bounded_options(value)
    assert clean == {'prefix': '', 'nested': {'empty': '', 'count': 7}}
    assert type(clean['prefix']) is str
    assert type(clean['nested']['empty']) is str
    assert type(clean['nested']['count']) is int


@pytest.mark.parametrize('options', ({}, {'prefix': ''}, {'prefix': 'queued-'}))
def test_canonical_snapshots_never_gain_later_package_defaults(notes, monkeypatch, options):
    catalog, _, _ = notes
    hooks = catalog.get('notes').hooks
    original = hooks.validate_options

    def later_defaults(value):
        clean = original({key: item for key, item in value.items() if key != 'added_later'})
        return dict(clean, added_later=value.get('added_later', 'current-default'))

    monkeypatch.setattr(hooks, 'validate_options', later_defaults)
    snapshot = {'organizer': 'notes', 'plugin_options': options, 'note_prefix': 'current-alias-'}
    before = copy.deepcopy(snapshot)
    assert _job_options({'plugin_id': 'notes', 'snapshot': snapshot}, catalog) == options
    assert canonical_policy(snapshot, catalog) == {'organizer': 'notes', 'plugin_options': options}
    assert snapshot == before
