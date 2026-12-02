"""Live-default launcher contracts; fixtures never load account credentials."""
import asyncio
import importlib
import json
import os
from pathlib import Path
import sqlite3
import sys
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import Mock

import pytest


def entrypoint():
    return importlib.import_module('organizer_entrypoint')


def test_default_routes_to_live_not_offline(monkeypatch):
    module = entrypoint()
    run = Mock(return_value=0)
    monkeypatch.setattr(module, 'run_live', run)
    assert module.main(['--config', '/fixture/config.yaml']) == 0
    args = run.call_args.args[0]
    assert not args.offline
    assert args.config == '/fixture/config.yaml'


def test_login_routes_to_login_only_module(monkeypatch):
    module = entrypoint()
    login = SimpleNamespace(main=Mock(return_value=0))
    monkeypatch.setitem(sys.modules, 'organizer_control.telegram_login', login)
    monkeypatch.setattr(module, 'run_live', Mock(side_effect=AssertionError('must not download')))
    assert module.main(['--login', '--replace-session', '--config', '/fixture/config.yaml',
                        '--sessions-dir', '/fixture/sessions']) == 0
    argv = login.main.call_args.args[0]
    assert '--replace-session' in argv
    assert argv[argv.index('--config') + 1] == '/fixture/config.yaml'
    assert argv[argv.index('--sessions-dir') + 1] == '/fixture/sessions'


def test_replace_requires_explicit_login():
    with pytest.raises(SystemExit) as exc:
        entrypoint().main(['--replace-session'])
    assert exc.value.code == 2


def test_offline_is_explicit_and_keeps_separate_server(monkeypatch):
    module = entrypoint()
    offline = SimpleNamespace(main=Mock(return_value=0))
    monkeypatch.setitem(sys.modules, 'organizer_server', offline)
    monkeypatch.setattr(module, 'run_live', Mock(side_effect=AssertionError('must stay offline')))
    assert module.main(['--offline', '--config', '/fixture/config.yaml', '--state-dir', '/fixture/state',
                        '--host', '127.0.0.1', '--port', '5111']) == 0
    argv = offline.main.call_args.args[0]
    assert '--offline' in argv
    assert argv[argv.index('--config') + 1] == '/fixture/config.yaml'
    assert argv[argv.index('--state-dir') + 1] == '/fixture/state'


def test_no_tty_missing_session_fails_before_import_or_state_write(tmp_path, monkeypatch, capsys):
    module = entrypoint()
    config = tmp_path / 'config.yaml'
    config.write_text('not used\n')
    monkeypatch.setattr(sys, 'stdin', SimpleNamespace(isatty=lambda: False))
    monkeypatch.setitem(sys.modules, 'media_downloader', None)
    args = module.parser().parse_args(['--config', str(config), '--sessions-dir', str(tmp_path / 'sessions'),
                                      '--state-dir', str(tmp_path / 'state')])
    assert module.run_live(args) == 2
    assert not (tmp_path / 'sessions').exists()
    assert not (tmp_path / 'state').exists()
    assert '--login' in capsys.readouterr().err


def test_session_authorization_probe_is_read_only(tmp_path):
    module = entrypoint()
    file = tmp_path / 'media_downloader.session'
    assert not module.session_authorized(file)
    assert not file.exists()
    with sqlite3.connect(file) as db:
        db.execute('CREATE TABLE sessions (user_id INTEGER)')
        db.execute('INSERT INTO sessions VALUES (NULL)')
    assert not module.session_authorized(file)
    with sqlite3.connect(file) as db:
        db.execute('UPDATE sessions SET user_id=700')
    before = file.read_bytes()
    assert module.session_authorized(file)
    assert before == file.read_bytes()


def test_live_holds_shared_lock_and_sets_runtime_paths(tmp_path, monkeypatch):
    module = entrypoint()
    config = tmp_path / 'config.yaml'
    config.write_text('fixture\n')
    events = []
    @contextmanager
    def lock(path, name='media_downloader'):
        events.append(('locked', str(path)))
        try:
            yield
        finally:
            events.append(('released', str(path)))
    monkeypatch.setitem(sys.modules, 'organizer_control.telegram_login', SimpleNamespace(session_lock=lock))
    app = SimpleNamespace()
    base = type('BaseClient', (), {})
    fake = SimpleNamespace(app=app, HookClient=base, _check_config=Mock(return_value=True))
    def run():
        assert events[0][0] == 'locked'
        assert len(events) == 1
        assert app.config_file == str(config)
        assert app.app_data_file == str(tmp_path / 'data.yaml')
        assert app.session_file_path == str(tmp_path / 'sessions')
        assert os.environ['TDL_ORGANIZER_RUNTIME'] == '1'
        assert os.environ['TDL_ORGANIZER_STATE_DIR'] == str(tmp_path / 'state')
    fake.main = run
    monkeypatch.setitem(sys.modules, 'media_downloader', fake)
    monkeypatch.setattr(sys, 'stdin', SimpleNamespace(isatty=lambda: True))
    monkeypatch.setattr(module, 'session_authorized', Mock(return_value=True))
    monitor = SimpleNamespace(start=Mock(), stop=Mock())
    monkeypatch.setattr(module, 'RuntimeHealth', Mock(return_value=monitor))
    monkeypatch.setenv('TDL_ORGANIZER_RUNTIME', '0')
    monkeypatch.setenv('TDL_ORGANIZER_STATE_DIR', 'old')
    args = module.parser().parse_args(['--config', str(config), '--sessions-dir', str(tmp_path / 'sessions'),
                                      '--state-dir', str(tmp_path / 'state')])
    assert module.run_live(args) == 0
    assert [event[0] for event in events] == ['locked', 'released']
    assert fake.HookClient is base
    monitor.start.assert_called_once()
    monitor.stop.assert_called_once()


def test_live_invalid_config_does_not_start_monitor(tmp_path, monkeypatch):
    module = entrypoint()
    config = tmp_path / 'config.yaml'
    config.write_text('fixture\n')
    @contextmanager
    def lock(*args, **kwargs):
        yield
    monkeypatch.setitem(sys.modules, 'organizer_control.telegram_login', SimpleNamespace(session_lock=lock))
    fake = SimpleNamespace(app=SimpleNamespace(), HookClient=type('Base', (), {}),
                           _check_config=Mock(return_value=False), main=Mock())
    monkeypatch.setitem(sys.modules, 'media_downloader', fake)
    monkeypatch.setattr(sys, 'stdin', SimpleNamespace(isatty=lambda: True))
    monkeypatch.setattr(module, 'session_authorized', Mock(return_value=True))
    monitor = Mock()
    monkeypatch.setattr(module, 'RuntimeHealth', monitor)
    args = module.parser().parse_args(['--config', str(config), '--sessions-dir', str(tmp_path / 'sessions')])
    assert module.run_live(args) == 2
    monitor.assert_not_called()
    fake.main.assert_not_called()


def test_health_evidence_uses_private_atomic_file(tmp_path):
    module = entrypoint()
    health = module.RuntimeHealth(SimpleNamespace(), tmp_path / 'state', tmp_path / 'sessions')
    health.write({'ready': False, 'account_verified': None})
    file = tmp_path / 'state/runtime-health.json'
    data = json.loads(file.read_text())
    assert data['ready'] is False
    assert isinstance(data['updated_unix'], float)
    assert file.stat().st_mode & 0o777 == 0o600
    assert not file.with_suffix('.next').exists()


def test_health_verifies_session_identity_without_printing_it(tmp_path):
    module = entrypoint()
    sessions = tmp_path / 'sessions'
    sessions.mkdir()
    with sqlite3.connect(sessions / 'media_downloader.session') as db:
        db.execute('CREATE TABLE sessions (user_id INTEGER)')
        db.execute('INSERT INTO sessions VALUES (700)')
    async def me():
        return SimpleNamespace(id=700)
    runtime = SimpleNamespace(client=SimpleNamespace(get_me=me))
    health = module.RuntimeHealth(SimpleNamespace(), tmp_path / 'state', sessions)
    assert asyncio.run(health.verify_account(runtime)) is True


def test_foreground_missing_session_uses_safe_login_before_live_lock(tmp_path, monkeypatch):
    module = entrypoint()
    config = tmp_path / 'config.yaml'
    config.write_text('fixture\n')
    calls = []
    authorized = [False]
    @contextmanager
    def lock(path, name='media_downloader'):
        assert authorized[0]
        calls.append('lock')
        yield
    def login_main(argv):
        assert calls == []
        assert argv[argv.index('--config') + 1] == str(config)
        assert argv[argv.index('--sessions-dir') + 1] == str(tmp_path / 'sessions')
        calls.append('safe-login')
        authorized[0] = True
        return 0
    monkeypatch.setattr(module, 'session_authorized', lambda path: authorized[0])
    monkeypatch.setattr(sys, 'stdin', SimpleNamespace(isatty=lambda: True))
    monkeypatch.setitem(sys.modules, 'organizer_control.telegram_login',
                        SimpleNamespace(main=login_main, session_lock=lock))
    original = type('Base', (), {})
    fake = SimpleNamespace(app=SimpleNamespace(), HookClient=original,
                           _check_config=Mock(return_value=True), main=Mock())
    def run():
        assert calls == ['safe-login', 'lock']
        with pytest.raises(RuntimeError, match='--login'):
            asyncio.run(fake.HookClient().authorize())
    fake.main = run
    monkeypatch.setitem(sys.modules, 'media_downloader', fake)
    monkeypatch.setattr(module, 'RuntimeHealth', Mock(return_value=SimpleNamespace(start=Mock(), stop=Mock())))
    args = module.parser().parse_args(['--config', str(config), '--sessions-dir', str(tmp_path / 'sessions')])
    assert module.run_live(args) == 0
    assert calls == ['safe-login', 'lock']
    assert fake.HookClient is original


def test_failed_safe_login_never_imports_live_or_creates_state(tmp_path, monkeypatch):
    module = entrypoint()
    config = tmp_path / 'config.yaml'
    config.write_text('fixture\n')
    monkeypatch.setattr(module, 'session_authorized', lambda path: False)
    monkeypatch.setattr(sys, 'stdin', SimpleNamespace(isatty=lambda: True))
    monkeypatch.setitem(sys.modules, 'organizer_control.telegram_login', SimpleNamespace(main=Mock(return_value=1)))
    monkeypatch.setitem(sys.modules, 'media_downloader', None)
    args = module.parser().parse_args(['--config', str(config), '--sessions-dir', str(tmp_path / 'sessions'),
                                      '--state-dir', str(tmp_path / 'state')])
    assert module.run_live(args) == 1
    assert not (tmp_path / 'sessions').exists()
    assert not (tmp_path / 'state').exists()


def test_entrypoint_unknown_secret_arguments_are_never_echoed(capsys):
    with pytest.raises(SystemExit) as exc:
        entrypoint().main(['--phone-code', 'NEVER_PRINT_PRIVATE_ARGUMENT'])
    assert exc.value.code == 2
    output = capsys.readouterr()
    assert 'NEVER_PRINT_PRIVATE_ARGUMENT' not in output.out + output.err


def test_release_image_does_not_default_to_offline():
    root = Path(__file__).resolve().parents[2]
    text = (root / 'Dockerfile.organizer').read_text()
    command = next(line for line in text.splitlines() if line.startswith('CMD '))
    assert json.loads(command[4:]) == ['python', 'organizer_entrypoint.py']
