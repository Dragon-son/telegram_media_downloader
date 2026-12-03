"""Routing configuration regressions; synthetic public rules only."""
import copy

import pytest

from organizer_control.config import ConfigStore
from organizer_control.errors import ValidationError


def route(plugin, **values):
    return dict(dict(plugin_id=plugin, enabled=True, authors=[], plugin_options={}), **values)


def test_legacy_read_normalizes_without_writing_or_inheriting_other_rules(tmp_path):
    config = ConfigStore(tmp_path / 'config.yaml')
    config.path.write_text('chat:\n- id: legacy_task\n  chat_id: -100123\n  organizer: custom\n  authors: [Alice]\n  plugin_options: {prefix: old}\n')
    before = config.path.read_bytes()
    channel = config.channels()[0]
    assert channel['routing_mode'] == 'single'
    assert channel['organizer_rules'] == [dict(id='legacy-custom', plugin_id='custom', enabled=True,
                                               authors=['Alice'], plugin_options={'prefix': 'old'})]
    assert config.path.read_bytes() == before


def test_first_match_roundtrip_generates_stable_ids_and_projects_only_first(tmp_path):
    config = ConfigStore(tmp_path / 'config.yaml')
    saved = config.save_channel(dict(chat_id=-100123, routing_mode='first_match',
                                    organizer_rules=[route('a', id='route-a'), route('b')]))
    assert saved['organizer'] == 'a'
    assert saved['routing_mode'] == 'first_match'
    assert saved['organizer_rules'][1]['id']
    original = copy.deepcopy(saved['organizer_rules'])
    config.save_channel({'title': 'new'}, saved['id'])
    restarted = ConfigStore(config.path).channels()[0]
    assert restarted['organizer_rules'] == original
    assert restarted['authors'] == original[0]['authors']
    assert restarted['plugin_options'] == original[0]['plugin_options']


@pytest.mark.parametrize('rules', [[], [route('a', id='same'), route('b', id='same')],
                                   [route('a'), route('a')], [route('p' + str(n)) for n in range(9)],
                                   [route('a', id='../bad')], [route('a', enabled='false')]])
def test_bad_first_match_rules_are_rejected_without_write(tmp_path, rules):
    config = ConfigStore(tmp_path / 'config.yaml')
    with pytest.raises(ValidationError):
        config.save_channel(dict(chat_id=-100123, routing_mode='first_match', organizer_rules=rules))
    assert not config.path.exists()


def test_switch_legacy_plugin_does_not_copy_authors_or_options(tmp_path):
    config = ConfigStore(tmp_path / 'config.yaml')
    saved = config.save_channel(dict(chat_id=-100123, organizer='a', authors=['Alice'], plugin_options={'prefix': 'A'}))
    updated = config.save_channel(dict(organizer='b'), saved['id'])
    assert updated['organizer_rules'][0]['authors'] == []
    assert updated['organizer_rules'][0]['plugin_options'] == {}


def test_all_disabled_remains_routed_and_ordinary_requires_no_routes(tmp_path):
    config = ConfigStore(tmp_path / 'config.yaml')
    saved = config.save_channel(dict(chat_id=-100123, routing_mode='first_match',
                                    organizer_rules=[route('a', enabled=False)]))
    assert saved['organizer'] == 'a'
    assert saved['organizer_rules'][0]['enabled'] is False
    with pytest.raises(ValidationError):
        config.save_channel(dict(routing_mode='single', organizer='', organizer_rules=[route('a')]), saved['id'])
    ordinary = config.save_channel(dict(routing_mode='single', organizer='', organizer_rules=[]), saved['id'])
    assert ordinary['organizer'] == ''
    assert ordinary['organizer_rules'] == []
