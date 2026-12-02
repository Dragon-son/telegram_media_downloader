"""离线验证原生 Telegram 登录入口；仅使用临时目录和替身客户端。"""
import asyncio
import io
import os
import stat
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from organizer_control import telegram_login as login


API_HASH = '0123456789abcdef0123456789abcdef'
TARGETS = ('media_downloader.session', 'media_downloader.session-journal',
           'media_downloader.session-wal', 'media_downloader.session-shm')


class Terminal(io.StringIO):
    def isatty(self):
        return True


def tree(path):
    if not path.exists():
        return None
    return {str(item.relative_to(path)): (item.read_bytes() if item.is_file() else None)
            for item in path.rglob('*')}


@pytest.fixture
def sandbox(tmp_path, monkeypatch):
    config = tmp_path / 'test-config.yaml'
    config.write_text(f'api_id: 12345\napi_hash: {API_HASH}\nproxy: null\n', encoding='utf-8')
    sessions = tmp_path / 'sessions'
    monkeypatch.setattr(sys, 'stdin', Terminal())
    return SimpleNamespace(root=tmp_path, config=config, sessions=sessions,
                           args=['--config', str(config), '--sessions-dir', str(sessions)])


@pytest.fixture
def fake_client(monkeypatch):
    state = SimpleNamespace(events=[], kwargs=None, start_hook=None, get_hook=None,
                            stop_hook=None, constructor_hook=None, instance=None)

    class FakeClient:
        def __init__(self, **kwargs):
            state.events.append('construct')
            state.kwargs = kwargs
            state.instance = self
            self.is_connected = False
            self.is_initialized = False
            if state.constructor_hook:
                state.constructor_hook()

        async def start(self):
            state.events.append('start')
            if state.start_hook:
                state.start_hook()
            self.is_connected = True
            self.is_initialized = True
            return self

        async def get_me(self):
            state.events.append('get_me')
            if state.get_hook:
                return state.get_hook()
            return SimpleNamespace(is_bot=False, phone='NEVER_PRINT_PHONE', id=7654321)

        async def stop(self):
            state.events.append('stop')
            if state.stop_hook:
                state.stop_hook()
            self.is_connected = False
            self.is_initialized = False

        async def disconnect(self):
            state.events.append('disconnect')
            self.is_connected = False

    monkeypatch.setattr(login, '_load_client', lambda: FakeClient)
    return state


def seed_sessions(sessions):
    sessions.mkdir()
    for name in TARGETS + ('media_downloader_bot.session', 'bot.session',
                            'other.session', 'media_downloader.session.extra'):
        (sessions / name).write_bytes(('original:' + name).encode())


def backups(sessions):
    return sorted(sessions.glob('media_downloader.backup-*'))


def test_import_has_no_state_or_client_side_effects(tmp_path):
    code = '''
import pathlib, socket, sys
root = pathlib.Path.cwd()
sys.addaudithook(lambda event, args: (_ for _ in ()).throw(AssertionError(event))
                if event in ('socket.connect', 'socket.bind', 'os.mkdir') else None)
import organizer_control.telegram_login
assert 'pyrogram' not in sys.modules
assert not list(root.iterdir())
'''
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE='1',
               PYTHONPATH=str(Path(__file__).resolve().parents[2]))
    completed = subprocess.run([sys.executable, '-c', code], cwd=tmp_path,
                               env=env, capture_output=True, text=True, timeout=20)
    assert completed.returncode == 0, completed.stderr


def test_lock_is_cross_process_nonblocking_and_reusable(sandbox):
    code = '''
import sys
from organizer_control.telegram_login import session_lock, SessionLockError
try:
    with session_lock(sys.argv[1]):
        pass
except SessionLockError:
    sys.exit(73)
'''
    with login.session_lock(sandbox.sessions):
        held = subprocess.run([sys.executable, '-c', code, str(sandbox.sessions)],
                              capture_output=True, text=True, timeout=10)
        assert held.returncode == 73, held.stderr
    released = subprocess.run([sys.executable, '-c', code, str(sandbox.sessions)],
                              capture_output=True, text=True, timeout=10)
    assert released.returncode == 0, released.stderr
    lockfile = sandbox.sessions / '.media_downloader.lock'
    assert lockfile.exists()  # 不删除锁 inode，避免旧等待者与新建锁绕过互斥。
    assert stat.S_IMODE(lockfile.stat().st_mode) == 0o600


def test_lock_releases_on_exception_and_rejects_unsafe_name(sandbox):
    with pytest.raises(ValueError):
        with login.session_lock(sandbox.sessions):
            raise ValueError('test')
    with login.session_lock(sandbox.sessions):
        pass
    with pytest.raises(login.SessionLockError):
        with login.session_lock(sandbox.sessions, '../escape'):
            pytest.fail('unsafe lock acquired')
    assert not (sandbox.root / '.escape.lock').exists()


@pytest.mark.parametrize('replace,existing', [(False, False), (True, False), (True, True)])
def test_first_or_replace_requires_tty_without_any_changes(sandbox, fake_client, monkeypatch,
                                                          capsys, replace, existing):
    if existing:
        seed_sessions(sandbox.sessions)
    before = tree(sandbox.root)
    monkeypatch.setattr(sys, 'stdin', io.StringIO(''))
    args = sandbox.args + (['--replace-session'] if replace else [])
    assert login.main(args) != 0
    assert tree(sandbox.root) == before
    assert fake_client.events == []
    output = capsys.readouterr()
    assert '-it' in output.err
    assert 'NEVER_PRINT_PHONE' not in output.out + output.err


@pytest.mark.parametrize('replace,existing', [(False, False), (True, True)])
def test_check_is_offline_and_does_not_create_or_change_sessions(sandbox, monkeypatch,
                                                                capsys, replace, existing):
    if existing:
        seed_sessions(sandbox.sessions)
    before = tree(sandbox.root)
    monkeypatch.setattr(sys, 'stdin', io.StringIO(''))
    monkeypatch.setattr(login, '_load_client', lambda: pytest.fail('check imported Client'))
    args = sandbox.args + ['--check'] + (['--replace-session'] if replace else [])
    assert login.main(args) == 0
    assert tree(sandbox.root) == before
    output = capsys.readouterr()
    assert API_HASH not in output.out + output.err
    assert '12345' not in output.out + output.err


@pytest.mark.parametrize('contents', [
    'api_id: 12345\n',
    f'api_id: true\napi_hash: {API_HASH}\n',
    f'api_id: 0\napi_hash: {API_HASH}\n',
    f'api_id: 2147483648\napi_hash: {API_HASH}\n',
    f'api_id: 1.2\napi_hash: {API_HASH}\n',
    f'api_id: "１２３"\napi_hash: {API_HASH}\n',
    'api_id: 12345\napi_hash: secret-invalid-hash\n',
    f'api_id: 12345\napi_hash: {API_HASH}\nproxy: unexpected\n',
    f'api_id: 12345\napi_hash: {API_HASH}\nproxy:\n  scheme: https\n  hostname: localhost\n  port: 1080\n',
    f'api_id: 12345\napi_hash: {API_HASH}\nproxy:\n  scheme: socks5\n  hostname: localhost\n  port: true\n',
    f'api_id: 12345\napi_hash: {API_HASH}\nproxy:\n  scheme: socks5\n  hostname: localhost\n  port: 65536\n',
    f'api_id: 12345\napi_hash: {API_HASH}\nproxy:\n  scheme: socks5\n  hostname: "bad\\nhost"\n  port: 1080\n',
    f'api_id: 12345\napi_hash: {API_HASH}\nproxy:\n  scheme: socks5\n  hostname: localhost\n  port: 1080\n  password: 123\n',
    f'api_id: 12345\napi_hash: {API_HASH}\nsession_string: NEVER_PRINT_SESSION\n',
    'broken: [NEVER_PRINT_YAML\n',
    '- not-a-mapping\n',
])
def test_invalid_config_precedes_all_session_mutations(sandbox, fake_client, capsys, contents):
    seed_sessions(sandbox.sessions)
    sandbox.config.write_text(contents, encoding='utf-8')
    before = tree(sandbox.root)
    assert login.main(sandbox.args + ['--replace-session']) != 0
    assert tree(sandbox.root) == before
    assert fake_client.events == []
    output = capsys.readouterr()
    assert not any(secret in output.out + output.err for secret in
                   (API_HASH, 'secret-invalid-hash', 'NEVER_PRINT_SESSION', 'NEVER_PRINT_YAML'))


def test_invalid_session_location_check_has_no_client_or_changes(sandbox, fake_client):
    sandbox.sessions.write_bytes(b'not a directory')
    before = tree(sandbox.root)
    assert login.main(sandbox.args + ['--check']) != 0
    assert tree(sandbox.root) == before
    assert fake_client.events == []


def test_client_lifecycle_parameters_and_private_new_session(sandbox, fake_client, capsys):
    def start():
        (sandbox.sessions / TARGETS[0]).write_bytes(b'new-session-test-fixture')
        with pytest.raises(login.SessionLockError):
            with login.session_lock(sandbox.sessions):
                pytest.fail('login did not hold lock')

    fake_client.start_hook = start
    assert login.main(sandbox.args) == 0
    assert fake_client.events == ['construct', 'start', 'get_me', 'stop']
    assert fake_client.kwargs == dict(name='media_downloader', workdir=str(sandbox.sessions),
                                    api_id=12345, api_hash=API_HASH, proxy=None,
                                    hide_password=True, no_updates=True, workers=1)
    assert stat.S_IMODE(sandbox.sessions.stat().st_mode) == 0o700
    assert stat.S_IMODE((sandbox.sessions / TARGETS[0]).stat().st_mode) == 0o600
    output = capsys.readouterr()
    assert 'NEVER_PRINT_PHONE' not in output.out + output.err
    assert API_HASH not in output.out + output.err


def test_proxy_and_ascii_api_id_string_are_normalized_only_for_sdk(sandbox, fake_client):
    sandbox.config.write_text(f'api_id: "0012345"\napi_hash: {API_HASH}\n'
                              'proxy:\n  scheme: socks5\n  hostname: localhost\n'
                              '  port: "1080"\n  username: example\n  password: hidden\n', encoding='utf-8')
    before = sandbox.config.read_bytes()
    assert login.main(sandbox.args) == 0
    assert fake_client.kwargs['api_id'] == 12345
    assert fake_client.kwargs['proxy'] == dict(scheme='socks5', hostname='localhost', port=1080,
                                               username='example', password='hidden')
    assert sandbox.config.read_bytes() == before


def test_existing_session_is_reused_without_backup_even_without_tty(sandbox, fake_client, monkeypatch):
    seed_sessions(sandbox.sessions)
    expected = {name: (sandbox.sessions / name).read_bytes() for name in TARGETS}
    monkeypatch.setattr(sys, 'stdin', io.StringIO(''))
    assert login.main(sandbox.args) == 0
    assert not backups(sandbox.sessions)
    assert {name: (sandbox.sessions / name).read_bytes() for name in TARGETS} == expected
    assert fake_client.events == ['construct', 'start', 'get_me', 'stop']


def test_replace_targets_only_exact_account_and_private_timestamped_backup(sandbox, fake_client):
    seed_sessions(sandbox.sessions)
    originals = tree(sandbox.sessions)

    def start():
        assert all(not (sandbox.sessions / name).exists() for name in TARGETS)
        (sandbox.sessions / TARGETS[0]).write_bytes(b'new-session-test-fixture')

    fake_client.start_hook = start
    assert login.main(sandbox.args + ['--replace-session']) == 0
    saved, = backups(sandbox.sessions)
    assert any(character.isdigit() for character in saved.name)
    assert stat.S_IMODE(saved.stat().st_mode) == 0o700
    assert set(tree(saved)) == set(TARGETS)
    for name in TARGETS:
        assert (saved / name).read_bytes() == originals[name]
        assert stat.S_IMODE((saved / name).stat().st_mode) == 0o600
    for name in ('media_downloader_bot.session', 'bot.session', 'other.session',
                 'media_downloader.session.extra'):
        assert (sandbox.sessions / name).read_bytes() == originals[name]
    assert (sandbox.sessions / TARGETS[0]).read_bytes() == b'new-session-test-fixture'


def test_lock_conflict_cannot_backup_or_start(sandbox, fake_client, capsys):
    seed_sessions(sandbox.sessions)
    with login.session_lock(sandbox.sessions):
        before = tree(sandbox.sessions)
        assert login.main(sandbox.args + ['--replace-session']) != 0
        assert tree(sandbox.sessions) == before
    assert fake_client.events == []
    assert '占用' in capsys.readouterr().err


@pytest.mark.parametrize('stage', ['construct', 'start', 'get_me'])
def test_failure_removes_only_new_partial_session_and_releases_lock(sandbox, fake_client, capsys, stage):
    def fail():
        for name in TARGETS:
            (sandbox.sessions / name).write_bytes(b'incomplete-fixture')
        (sandbox.sessions / 'bot.session').write_bytes(b'keep-bot')
        raise RuntimeError('NEVER_PRINT_EXCEPTION_OR_SESSION')

    if stage == 'construct':
        fake_client.constructor_hook = fail
    elif stage == 'start':
        fake_client.start_hook = fail
    else:
        fake_client.get_hook = fail
    assert login.main(sandbox.args) != 0
    assert all(not (sandbox.sessions / name).exists() for name in TARGETS)
    assert (sandbox.sessions / 'bot.session').read_bytes() == b'keep-bot'
    if stage != 'construct':
        assert fake_client.events[-1] == 'stop'
    with login.session_lock(sandbox.sessions):
        pass
    output = capsys.readouterr()
    assert 'NEVER_PRINT_EXCEPTION_OR_SESSION' not in output.out + output.err


def test_replace_failure_restores_previous_session_and_keeps_backup(sandbox, fake_client):
    seed_sessions(sandbox.sessions)
    originals = tree(sandbox.sessions)

    def fail():
        for name in TARGETS:
            (sandbox.sessions / name).write_bytes(b'new-incomplete-fixture')
        raise RuntimeError('fixture failure')

    fake_client.start_hook = fail
    assert login.main(sandbox.args + ['--replace-session']) != 0
    saved, = backups(sandbox.sessions)
    for name, data in originals.items():
        assert (sandbox.sessions / name).read_bytes() == data
    assert {name: (saved / name).read_bytes() for name in TARGETS} == {
        name: originals[name] for name in TARGETS}


def test_reused_session_failure_never_deletes_existing(sandbox, fake_client):
    seed_sessions(sandbox.sessions)
    originals = tree(sandbox.sessions)
    fake_client.get_hook = lambda: (_ for _ in ()).throw(RuntimeError('fixture failure'))
    assert login.main(sandbox.args) != 0
    assert not backups(sandbox.sessions)
    for name, data in originals.items():
        assert (sandbox.sessions / name).read_bytes() == data


def test_backup_copy_failure_never_removes_original_data(sandbox, fake_client, monkeypatch):
    seed_sessions(sandbox.sessions)
    originals = tree(sandbox.sessions)
    original_copy = login._copy_private
    calls = []

    def fail_second(source, destination):
        calls.append(source)
        if len(calls) == 2:
            raise OSError('NEVER_PRINT_COPY_ERROR')
        return original_copy(source, destination)

    monkeypatch.setattr(login, '_copy_private', fail_second)
    assert login.main(sandbox.args + ['--replace-session']) != 0
    assert fake_client.events == []
    for name, data in originals.items():
        assert (sandbox.sessions / name).read_bytes() == data


def test_unlink_failure_after_backup_preserves_all_data(sandbox, fake_client, monkeypatch):
    seed_sessions(sandbox.sessions)
    originals = tree(sandbox.sessions)
    original_unlink = Path.unlink
    failed = []

    def fail_once(path, *args, **kwargs):
        if path == sandbox.sessions / TARGETS[1] and not failed:
            failed.append(True)
            raise OSError('NEVER_PRINT_UNLINK_ERROR')
        return original_unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, 'unlink', fail_once)
    assert login.main(sandbox.args + ['--replace-session']) != 0
    assert fake_client.events == []
    saved, = backups(sandbox.sessions)
    for name in TARGETS:
        assert (saved / name).read_bytes() == originals[name]
        assert (sandbox.sessions / name).read_bytes() == originals[name]


def test_session_symlink_is_rejected_without_touching_external_file(sandbox, fake_client):
    sandbox.sessions.mkdir()
    outside = sandbox.root / 'outside-session'
    outside.write_bytes(b'keep-outside')
    (sandbox.sessions / TARGETS[0]).symlink_to(outside)
    before = tree(sandbox.root)
    assert login.main(sandbox.args + ['--replace-session']) != 0
    assert tree(sandbox.root) == before
    assert fake_client.events == []


def test_bot_session_cannot_be_accepted_as_user_login(sandbox, fake_client):
    fake_client.get_hook = lambda: SimpleNamespace(is_bot=True, phone='NEVER_PRINT_BOT')
    assert login.main(sandbox.args) != 0
    assert fake_client.events[-1] == 'stop'


@pytest.mark.parametrize('option', ['--phone-number', '--phone-code', '--password',
                                   '--session-string', '--bot-token', '--unknown'])
def test_sensitive_cli_arguments_are_unsupported_and_never_echoed(sandbox, capsys, option):
    assert login.main(sandbox.args + [option, 'NEVER_PRINT_ARGUMENT']) != 0
    assert not sandbox.sessions.exists()
    output = capsys.readouterr()
    assert 'NEVER_PRINT_ARGUMENT' not in output.out + output.err


@pytest.fixture
def native_client():
    async def load():
        return login._load_client()
    return asyncio.run(load())


def test_native_authorizer_prompts_are_hidden_and_sdk_output_is_suppressed(sandbox, monkeypatch,
                                                                        capsys, native_client):
    from pyrogram import enums
    from pyrogram.types import User

    Client = native_client
    prompts = []
    inputs = iter(['+999000000000', 'y', '12345'])
    calls = []

    async def hidden_input(prompt, terminal):
        prompts.append(prompt)
        return next(inputs)

    async def start(client):
        calls.append('start')
        print('NEVER_PRINT_SDK_PAYLOAD')
        await client.authorize()

    async def sent_code(*args):
        return SimpleNamespace(type=enums.SentCodeType.APP, phone_code_hash='fixture-code-hash')

    async def signed_in(*args):
        return User(id=123, is_self=True, first_name='NEVER_PRINT_ACCOUNT')

    async def get_me(client):
        calls.append('get_me')
        return User(id=123, is_bot=False, first_name='NEVER_PRINT_ACCOUNT')

    async def stop(client):
        calls.append('stop')

    monkeypatch.setattr(login, '_load_client', lambda: Client)
    monkeypatch.setattr(login, '_terminal_input', hidden_input)
    monkeypatch.setattr(Client, 'start', start)
    monkeypatch.setattr(Client, 'send_code', sent_code)
    monkeypatch.setattr(Client, 'sign_in', signed_in)
    monkeypatch.setattr(Client, 'get_me', get_me)
    monkeypatch.setattr(Client, 'stop', stop)
    assert login.main(sandbox.args) == 0
    assert calls == ['start', 'get_me', 'stop']
    assert len(prompts) == 3
    assert '+999000000000' not in ''.join(prompts)
    output = capsys.readouterr()
    assert not any(secret in output.out + output.err for secret in
                   ('NEVER_PRINT_SDK_PAYLOAD', 'NEVER_PRINT_ACCOUNT', '+999000000000', '12345'))


@pytest.mark.parametrize('input_value', [EOFError(), '+1234:BOT_SECRET', 'SESSION_STRING_FIXTURE'])
def test_native_prompt_eof_bot_token_or_session_string_aborts_safely(sandbox, monkeypatch,
                                                                   capsys, input_value, native_client):
    Client = native_client

    stopped = []

    async def hidden_input(prompt, terminal):
        if isinstance(input_value, Exception):
            raise input_value
        return input_value

    async def start(client):
        await client.authorize()

    async def stop(client):
        stopped.append(True)

    monkeypatch.setattr(login, '_load_client', lambda: Client)
    monkeypatch.setattr(login, '_terminal_input', hidden_input)
    monkeypatch.setattr(Client, 'start', start)
    monkeypatch.setattr(Client, 'stop', stop)
    assert login.main(sandbox.args) != 0
    assert stopped == [True]
    assert all(not (sandbox.sessions / name).exists() for name in TARGETS)
    output = capsys.readouterr()
    assert 'BOT_SECRET' not in output.out + output.err
    assert 'SESSION_STRING_FIXTURE' not in output.out + output.err


@pytest.mark.parametrize('permissions', [0o500, 0o600])
def test_check_rejects_unusable_directory_without_changing_it(sandbox, fake_client, permissions):
    sandbox.sessions.mkdir(mode=permissions)
    try:
        assert login.main(sandbox.args + ['--check']) != 0
        assert stat.S_IMODE(sandbox.sessions.stat().st_mode) == permissions
        assert not list(sandbox.sessions.iterdir())
        assert fake_client.events == []
    finally:
        sandbox.sessions.chmod(0o700)


def test_lock_symlink_is_rejected_without_touching_other_file(sandbox, fake_client):
    sandbox.sessions.mkdir()
    outside = sandbox.root / 'outside-lock'
    outside.write_bytes(b'keep-outside')
    (sandbox.sessions / '.media_downloader.lock').symlink_to(outside)
    before = tree(sandbox.root)
    assert login.main(sandbox.args) != 0
    assert tree(sandbox.root) == before
    assert fake_client.events == []


def test_stop_failure_is_not_reported_as_success_and_partial_files_are_removed(sandbox,
                                                                            fake_client):
    fake_client.start_hook = lambda: (sandbox.sessions / TARGETS[0]).write_bytes(b'partial')
    fake_client.stop_hook = lambda: (_ for _ in ()).throw(RuntimeError('NEVER_PRINT_STOP_ERROR'))
    assert login.main(sandbox.args) != 0
    assert 'stop' in fake_client.events
    assert all(not (sandbox.sessions / name).exists() for name in TARGETS)
    with login.session_lock(sandbox.sessions):
        pass


def test_keyboard_interrupt_during_login_cleans_up_and_returns_integer(sandbox, fake_client):
    def interrupted():
        (sandbox.sessions / TARGETS[0]).write_bytes(b'partial')
        raise KeyboardInterrupt()

    fake_client.start_hook = interrupted
    result = login.main(sandbox.args)
    assert type(result) is int and result != 0
    assert fake_client.events[-1] == 'stop'
    assert all(not (sandbox.sessions / name).exists() for name in TARGETS)


def test_process_umask_and_logging_policy_are_restored_on_failure(sandbox, fake_client):
    import logging

    before_mask = os.umask(0o022)
    os.umask(before_mask)
    before_logging = logging.root.manager.disable
    fake_client.start_hook = lambda: (_ for _ in ()).throw(RuntimeError('fixture failure'))
    assert login.main(sandbox.args) != 0
    current_mask = os.umask(before_mask)
    assert current_mask == before_mask
    assert logging.root.manager.disable == before_logging


@pytest.mark.parametrize('password', ['NEVER_PRINT_2FA', ''])
def test_actual_native_two_factor_flow_never_echoes_password_or_hint(sandbox, monkeypatch,
                                                                   capsys, native_client, password):
    from pyrogram import enums
    from pyrogram.errors import SessionPasswordNeeded
    from pyrogram.types import User

    Client = native_client
    answers = iter(['+999000000000', 'y', '12345', password])
    prompts, stopped, checked = [], [], []

    async def hidden_input(prompt, terminal):
        prompts.append(prompt)
        return next(answers)

    async def start(client):
        assert client.hide_password is True
        assert client.no_updates is True
        assert client.plugins is None and client.bot_token is None
        await client.authorize()

    async def sent_code(*args):
        return SimpleNamespace(type=enums.SentCodeType.APP, phone_code_hash='fixture-code-hash')

    async def need_password(*args):
        raise SessionPasswordNeeded()

    async def hint(*args):
        return 'NEVER_PRINT_PASSWORD_HINT'

    async def check_password(client, value):
        checked.append(value)
        return User(id=123, is_self=True)

    async def get_me(client):
        return User(id=123, is_bot=False)

    async def stop(client):
        stopped.append(True)

    monkeypatch.setattr(login, '_load_client', lambda: Client)
    monkeypatch.setattr(login, '_terminal_input', hidden_input)
    monkeypatch.setattr(Client, 'start', start)
    monkeypatch.setattr(Client, 'send_code', sent_code)
    monkeypatch.setattr(Client, 'sign_in', need_password)
    monkeypatch.setattr(Client, 'get_password_hint', hint)
    monkeypatch.setattr(Client, 'check_password', check_password)
    monkeypatch.setattr(Client, 'get_me', get_me)
    monkeypatch.setattr(Client, 'stop', stop)
    assert login.main(sandbox.args) == (0 if password else 1)
    assert stopped == [True]
    assert checked == ([password] if password else [])
    assert len(prompts) == 4
    output = capsys.readouterr()
    assert not any(secret in output.out + output.err for secret in
                   ('NEVER_PRINT_2FA', 'NEVER_PRINT_PASSWORD_HINT', '+999000000000', '12345'))


def test_missing_real_tty_is_rejected_without_echo_fallback(sandbox, monkeypatch,
                                                           native_client, capsys):
    import getpass
    Client = native_client

    async def start(client):
        await client.authorize()

    async def stop(client):
        pass

    def fallback(*args, **kwargs):
        pytest.fail('getpass echo fallback must never be called')

    monkeypatch.setattr(login, '_load_client', lambda: Client)
    monkeypatch.setattr(getpass, 'getpass', fallback)
    monkeypatch.setattr(Client, 'start', start)
    monkeypatch.setattr(Client, 'stop', stop)
    assert login.main(sandbox.args) != 0
    assert 'fallback' not in capsys.readouterr().out


def test_native_partial_sqlite_storage_is_closed_before_failed_session_cleanup(sandbox, monkeypatch,
                                                                             native_client):
    Client = native_client
    opened = []

    async def start(client):
        await client.storage.open()
        opened.append(client)
        raise RuntimeError('NEVER_PRINT_PARTIAL_STORAGE')

    monkeypatch.setattr(login, '_load_client', lambda: Client)
    monkeypatch.setattr(Client, 'start', start)
    assert login.main(sandbox.args) != 0
    assert len(opened) == 1
    assert all(not (sandbox.sessions / name).exists() for name in TARGETS)
    import sqlite3
    with pytest.raises(sqlite3.ProgrammingError):
        opened[0].storage.conn.execute('SELECT 1')


def test_python_module_check_and_bad_arguments_have_real_exit_codes(sandbox):
    command = [sys.executable, '-m', 'organizer_control.telegram_login', *sandbox.args]
    before = tree(sandbox.root)
    checked = subprocess.run(command + ['--check'], capture_output=True, text=True, timeout=20)
    assert checked.returncode == 0, checked.stderr
    assert tree(sandbox.root) == before
    rejected = subprocess.run(command + ['--session-string', 'NEVER_PRINT_ARGUMENT'],
                              capture_output=True, text=True, timeout=20)
    assert rejected.returncode == 2
    assert 'NEVER_PRINT_ARGUMENT' not in rejected.stdout + rejected.stderr
    assert tree(sandbox.root) == before


def test_native_start_stop_disables_update_handlers_and_never_loads_application(sandbox, monkeypatch,
                                                                             native_client):
    from pyrogram.storage.file_storage import FileStorage
    from pyrogram.types import User

    Client = native_client
    clients, events = [], []
    watched = ('media_downloader', 'module.app', 'module.bot', 'organizer_server')
    imported_before = {name for name in watched if name in sys.modules}

    async def connect(client):
        clients.append(client)
        events.append('connect')
        client.is_connected = True
        return True

    async def invoke(client, request, *args, **kwargs):
        events.append(type(request).__name__)
        return SimpleNamespace()

    async def get_me(client):
        events.append('get_me')
        return User(id=123, is_bot=False)

    async def disconnect(client):
        events.append('disconnect')
        client.is_connected = False

    async def is_bot(storage):
        return False

    async def save(storage):
        events.append('save')

    monkeypatch.setattr(login, '_load_client', lambda: Client)
    monkeypatch.setattr(Client, 'connect', connect)
    monkeypatch.setattr(Client, 'invoke', invoke)
    monkeypatch.setattr(Client, 'get_me', get_me)
    monkeypatch.setattr(Client, 'disconnect', disconnect)
    monkeypatch.setattr(FileStorage, 'is_bot', is_bot)
    monkeypatch.setattr(FileStorage, 'save', save)
    assert login.main(sandbox.args) == 0
    client, = clients
    assert client.no_updates is True and client.plugins is None
    assert client.dispatcher.handler_worker_tasks == []
    assert not client.is_initialized and not client.is_connected
    assert events == ['connect', 'GetState', 'get_me', 'get_me', 'save', 'disconnect']
    assert {name for name in watched if name in sys.modules} == imported_before
