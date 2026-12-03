"""Explicit rule decisions run in the actual restricted worker, never host exec."""
import pytest

from organizer import OrganizerEngine
from organizer.packages import PackageCatalog
from organizer.errors import OrganizerError, PluginExecutionError, PluginTimeoutError

BASE = '''
def parse(message, options):
    return {"metadata": {"title": "synthetic", "author": "Alice", "plot": ""}}
def plan(message, parsed, options):
    return {"items": [{"key": "one", "directory": "synthetic", "files": [{"path": "note.txt", "text": "ok"}]}]}
'''
MESSAGE = {"chat_id": -100123, "message_id": 1, "caption": "A", "media": []}


def engine(tmp_path, code=BASE, **kwargs):
    result = OrganizerEngine(tmp_path / 'state', packages=PackageCatalog(tmp_path / 'packages'), **kwargs)
    result.plugins.create('a', 'A', 'a.py', code)
    return result


def decision(status='matched', reason='synthetic'):
    return '\ndef match(message, options):\n    return ' + repr({'status': status, 'reason': reason, 'metadata': {'author': 'Alice'}}) + '\n'


def test_old_rule_explicitly_unsupported_but_single_preview_unchanged(tmp_path):
    e = engine(tmp_path)
    assert e.match('a', MESSAGE)['status'] == 'unsupported'
    assert e.preview('a', MESSAGE)['metadata']['title'] == 'synthetic'
    assert e.plugins.get('a')['supports_match'] is False
    assert e.plugins.list()[0]['supports_match'] is False


def test_match_version_pin_and_static_discovery(tmp_path):
    e = engine(tmp_path, BASE + decision())
    assert e.plugins.get('a')['supports_match'] is True
    assert e.plugins.list()[0]['supports_match'] is True
    assert e.match('a', MESSAGE) == {'status': 'matched', 'reason': 'synthetic', 'metadata': {'author': 'Alice'}, 'plugin_id': 'a', 'plugin_version': 1}
    e.plugins.update('a', BASE + decision('unmatched'), expected_version=1)
    assert e.match('a', MESSAGE, {'plugin_version': 1})['status'] == 'matched'
    assert e.match('a', MESSAGE)['status'] == 'unmatched'


@pytest.mark.parametrize('status', ['unmatched', 'rejected'])
def test_skip_blocks_parse_plan_preview_and_direct_io(tmp_path, status):
    from organizer.errors import RuleMatchSkip
    code = BASE.replace('return {"metadata":', 'raise ValueError("parse must not run")\n    return {"metadata":') + decision(status)
    e = engine(tmp_path, code)
    assert e.match('a', MESSAGE)['status'] == status
    for callback in [lambda: e.preview('a', MESSAGE), lambda: e.organize('a', MESSAGE, {}, tmp_path / 'out')]:
        with pytest.raises(RuleMatchSkip) as caught:
            callback()
        assert caught.value.status == status
        assert caught.value.reason == 'synthetic'
    assert not (tmp_path / 'out').exists()


@pytest.mark.parametrize('expression', ['None', 'True', '{}', '{"status":"oops","reason":"x"}',
                                      '{"status":"matched","reason":2}',
                                      '{"status":"matched","reason":"x","extra":1}',
                                      '{"status":"matched","reason":"x","metadata":{"author":1}}',
                                      '{"status":"matched","reason":"x","metadata":{"token":"x"}}',
                                      '{"status":"matched","reason":"x"*513}',
                                      '{"status":"matched","reason":"bad\\x00reason"}'])
def test_malformed_decision_is_failure_not_skip(tmp_path, expression):
    e = engine(tmp_path, BASE + '\ndef match(message, options):\n    return ' + expression + '\n')
    with pytest.raises(OrganizerError):
        e.match('a', MESSAGE)
    with pytest.raises(OrganizerError):
        e.preview('a', MESSAGE)


@pytest.mark.parametrize('signature', ['message', 'message, options, extra', '*args', 'message, *, options'])
def test_match_signature_is_validated_without_executing(tmp_path, signature):
    e = engine(tmp_path)
    checked = e.plugins.validate(BASE + '\ndef match(' + signature + '):\n    return {}\n')
    assert checked['valid'] is False


def test_exception_and_timeout_are_not_unmatched(tmp_path):
    e = engine(tmp_path, BASE + '\ndef match(message, options):\n    raise ValueError("boom")\n', timeout=0.1)
    with pytest.raises(PluginExecutionError):
        e.match('a', MESSAGE)
    e.plugins.update('a', BASE + '\ndef match(message, options):\n    while True:\n        pass\n', expected_version=1)
    with pytest.raises(PluginTimeoutError):
        e.match('a', MESSAGE)


def test_match_only_does_not_run_plan_and_receives_clean_options(tmp_path):
    code = BASE.replace('return {"items":', 'raise ValueError("plan sentinel")\n    return {"items":')
    code += '''
def match(message, options):
    assert options.get("authors") == ["Alice"]
    assert "api_token" not in options
    assert "plugin_version" not in options
    return {"status": "matched", "reason": "ok"}
'''
    e = engine(tmp_path, code)
    assert e.match('a', MESSAGE, {'authors': ['Alice'], 'api_token': 'not-forwarded'})['status'] == 'matched'
    with pytest.raises(PluginExecutionError):
        e.preview('a', MESSAGE, {'authors': ['Alice']})
    with pytest.raises(OrganizerError):
        e.match('a', MESSAGE, {'expected_media_count': 1})
