"""Terminal-only Telegram user authorization, independent of the downloader.

Importing this module does not import Pyrogram, create files, or connect to Telegram.
The reusable ``session_lock`` must also surround the live client's entire lifetime.
No phone/code/password/session-string arguments or HTTP login surface are provided.
"""
from __future__ import annotations

import argparse
import asyncio
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from datetime import datetime, timezone
import fcntl
import importlib
import io
import logging
import os
from pathlib import Path
import re
import shutil
import stat
import sys
import termios
import uuid


SESSION_NAME = 'media_downloader'
_SESSION_FILES = tuple(SESSION_NAME + '.session' + suffix
                       for suffix in ('', '-journal', '-wal', '-shm'))


class LoginError(RuntimeError):
    """A safe category, never an upstream exception or configuration value."""


class SessionLockError(LoginError):
    """The shared session lock is held elsewhere or cannot safely be acquired."""


class _ConfigError(LoginError):
    pass


class _LocationError(LoginError):
    pass


class _TerminalError(LoginError):
    pass


class _BackupError(LoginError):
    pass


class _RecoveryError(LoginError):
    pass


class _InputError(LoginError):
    pass


class _AuthorizationError(LoginError):
    pass


class _ArgumentError(LoginError):
    pass


@contextmanager
def _private_creation():
    previous = os.umask(0o077)
    try:
        yield
    finally:
        os.umask(previous)


def _location(session_dir):
    """Read-only preflight, including when the requested directory is absent."""
    try:
        directory = Path(os.path.abspath(os.fspath(session_dir)))
        for part in (directory, *directory.parents):
            try:
                info = part.lstat()
            except FileNotFoundError:
                continue
            if not stat.S_ISDIR(info.st_mode):
                raise _LocationError()
        ancestor = directory
        while not ancestor.exists():
            ancestor = ancestor.parent
        if not os.access(ancestor, os.R_OK | os.W_OK | os.X_OK):
            raise _LocationError()
        # Fail safely even when root's access(2) would bypass permission bits.
        mode = ancestor.stat().st_mode
        if not mode & 0o222 or not mode & 0o111:
            raise _LocationError()
        _session_files(directory)
        return directory
    except (OSError, TypeError, ValueError):
        raise _LocationError() from None


def _session_files(directory):
    result = []
    for name in _SESSION_FILES:
        target = directory / name
        try:
            info = target.lstat()
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise _LocationError()
        result.append(target)
    return result


@contextmanager
def session_lock(session_dir, name='media_downloader'):
    """Hold a Linux nonblocking exclusive flock until context exit.

    The persistent private lock file is ``<session_dir>/.<name>.lock``. Never
    unlink it: replacing its inode would permit two independent holders. This
    function creates only the sessions directory and lock, not a Telegram client.
    All callers (login and live runtime) must use this same lock and directory.
    """
    descriptor = None
    try:
        if not isinstance(name, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,80}', name):
            raise SessionLockError()
        directory = _location(session_dir)
        with _private_creation():
            directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            descriptor = os.open(directory / f'.{name}.lock',
                                 os.O_RDWR | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW,
                                 0o600)
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise SessionLockError()
        os.fchmod(descriptor, 0o600)
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except (OSError, LoginError, TypeError, ValueError):
        if descriptor is not None:
            os.close(descriptor)
        raise SessionLockError() from None
    try:
        yield
    finally:
        # close releases flock even if the protected operation raises.
        os.close(descriptor)


def _decimal(value, minimum, maximum):
    if type(value) is int:
        number = value
    elif isinstance(value, str) and re.fullmatch(r'[0-9]{1,20}', value):
        number = int(value)
    else:
        raise _ConfigError()
    if not minimum <= number <= maximum:
        raise _ConfigError()
    return number


def _settings(config_path):
    try:
        import yaml

        with Path(config_path).open('r', encoding='utf-8') as source:
            config = yaml.safe_load(source)
        if not isinstance(config, dict) or 'session_string' in config:
            raise _ConfigError()
        api_id = _decimal(config.get('api_id'), 1, 2**31 - 1)
        api_hash = config.get('api_hash')
        if not isinstance(api_hash, str) or not re.fullmatch(r'[0-9a-fA-F]{32}', api_hash):
            raise _ConfigError()
        proxy = config.get('proxy')
        if proxy is None or proxy == {}:
            proxy = None
        else:
            if not isinstance(proxy, dict) or set(proxy) - {
                    'scheme', 'hostname', 'port', 'username', 'password'}:
                raise _ConfigError()
            if proxy.get('scheme') not in ('socks4', 'socks5', 'http'):
                raise _ConfigError()
            hostname = proxy.get('hostname')
            if (not isinstance(hostname, str) or not hostname or len(hostname) > 253
                    or any(character.isspace() or ord(character) < 33 or ord(character) == 127
                           for character in hostname)
                    or any(character in hostname for character in '/\\@?#')):
                raise _ConfigError()
            proxy = dict(proxy, port=_decimal(proxy.get('port'), 1, 65535))
            for key in ('username', 'password'):
                if proxy.get(key) is not None and not isinstance(proxy[key], str):
                    raise _ConfigError()
        return {'api_id': api_id, 'api_hash': api_hash, 'proxy': proxy}
    except Exception:
        # Includes YAML scanner errors, which can otherwise expose the source.
        raise _ConfigError() from None


def _copy_private(source, destination):
    """Create and fsync one new private file without following symbolic links."""
    flags = os.O_CLOEXEC | os.O_NOFOLLOW
    source_fd = os.open(source, os.O_RDONLY | flags)
    try:
        info = os.fstat(source_fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise _LocationError()
        destination_fd = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL | flags, 0o600)
        try:
            os.fchmod(destination_fd, 0o600)
            with os.fdopen(os.dup(source_fd), 'rb') as reader, \
                    os.fdopen(os.dup(destination_fd), 'wb') as writer:
                shutil.copyfileobj(reader, writer)
                writer.flush()
                os.fsync(writer.fileno())
        finally:
            os.close(destination_fd)
    finally:
        os.close(source_fd)


def _sync_directory(directory):
    descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _restore_missing(backup, originals, directory):
    for name in originals:
        destination = directory / name
        if not destination.exists():
            _copy_private(backup / name, destination)
    _sync_directory(directory)


def _backup_session(directory):
    """Copy every exact sidecar durably before removing any original file.

    Failed copying leaves all originals in place. Failed removal restores missing
    originals; a complete backup remains available even if restoration also fails.
    A successful replacement also retains its backup; it is never auto-deleted.
    """
    originals = [path.name for path in _session_files(directory)]
    if not originals:
        return None
    stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S.%fZ')
    backup = directory / f'{SESSION_NAME}.backup-{stamp}-{uuid.uuid4().hex[:12]}'
    complete = False
    try:
        backup.mkdir(mode=0o700)
        backup.chmod(0o700)
        for name in originals:
            _copy_private(directory / name, backup / name)
        _sync_directory(backup)
        _sync_directory(directory)
        complete = True
        for name in originals:
            (directory / name).unlink()
        _sync_directory(directory)
        return backup
    except BaseException:
        if complete:
            try:
                _restore_missing(backup, originals, directory)
            except Exception:
                raise _RecoveryError() from None
        else:
            # A partial backup is expendable, but the untouched originals are not.
            for name in originals:
                try:
                    (backup / name).unlink(missing_ok=True)
                except OSError:
                    pass
            try:
                backup.rmdir()
            except OSError:
                pass
        raise _BackupError() from None


def _failed_session_cleanup(directory, original_names, backup):
    """Remove only newly created files, or restore an explicit replacement."""
    try:
        for target in _session_files(directory):
            if backup is not None or target.name not in original_names:
                target.unlink()
        if backup is not None:
            _restore_missing(backup, original_names, directory)
        else:
            _sync_directory(directory)
    except Exception:
        raise _RecoveryError() from None


def _is_terminal():
    try:
        return bool(sys.stdin.isatty())
    except (AttributeError, OSError):
        return False


def _load_client():
    # Deliberately lazy: --check and module import never import/construct Pyrogram.
    from pyrogram import Client
    return Client


@contextmanager
def _quiet_sdk():
    """Native SDK prints may contain phone, password hint, RPC or user data."""
    previous = logging.root.manager.disable
    try:
        logging.disable(sys.maxsize)
        with io.StringIO() as sink, redirect_stdout(sink), redirect_stderr(sink):
            yield
    finally:
        logging.disable(previous)


def _prompt_spec(prompt):
    # Accept only our own already-sanitized labels as well as native prompts.
    safe_prompts = {
        '请输入 Telegram 手机号（仅用户账户，输入不回显）: ': 'phone',
        '确认使用刚才输入的手机号？(y/N): ': 'confirm',
        '请输入 Telegram 验证码（输入不回显）: ': 'code',
        '请输入 Telegram 两步验证密码（输入不回显）: ': 'password',
    }
    if prompt in safe_prompts:
        return prompt, safe_prompts[prompt]
    # Never display the native confirmation prompt: it interpolates the phone.
    if prompt.startswith('Enter phone number or bot token:'):
        return '请输入 Telegram 手机号（仅用户账户，输入不回显）: ', 'phone'
    if prompt.startswith('Is "') and prompt.endswith('correct? (y/N): '):
        return '确认使用刚才输入的手机号？(y/N): ', 'confirm'
    if prompt.startswith('Enter confirmation code:'):
        return '请输入 Telegram 验证码（输入不回显）: ', 'code'
    if prompt.startswith('Enter password (empty to recover):'):
        return '请输入 Telegram 两步验证密码（输入不回显）: ', 'password'
    # Do not create accounts, recover passwords or disclose email/hints.
    raise _InputError()


def _validate_input(value, kind):
    if not isinstance(value, str):
        raise _InputError()
    if kind == 'phone' and not re.fullmatch(r'\+?[0-9]{5,20}', value):
        raise _InputError()
    if kind == 'code' and not re.fullmatch(r'[0-9]{4,12}', value):
        raise _InputError()
    if kind == 'password' and not value:
        raise _InputError()
    if kind == 'confirm' and value.lower() not in ('y', 'n', ''):
        raise _InputError()
    return value


async def _terminal_input(prompt, terminal):
    """Read one hidden line without a worker thread.

    Pyrogram's native ``ainput`` uses a temporary executor and its shutdown
    waits for ``getpass``. A cancellation can therefore leave asyncio.run()
    waiting forever on a thread blocked in the TTY. Keep the terminal in
    canonical mode, disable only echo, and let the event loop watch the TTY
    directly. Cancellation and signals run the restoration finally block.
    """
    label, kind = _prompt_spec(prompt)
    if not _is_terminal():
        raise _TerminalError()
    try:
        input_fd = sys.stdin.fileno()
        if not os.isatty(input_fd):
            raise _TerminalError()
        original = termios.tcgetattr(input_fd)
    except (_TerminalError, AttributeError, OSError, termios.error):
        raise _TerminalError() from None

    try:
        terminal.write(label)
        terminal.flush()
    except (AttributeError, OSError):
        raise _TerminalError() from None

    hidden = original.copy()
    hidden[3] = (hidden[3] | termios.ICANON | termios.ISIG) & ~(termios.ECHO | termios.ECHONL)
    loop = asyncio.get_running_loop()
    result = loop.create_future()
    data = bytearray()
    changed = False

    def finish(exc=None):
        if result.done():
            return
        if exc is None:
            result.set_result(bytes(data))
        else:
            result.set_exception(exc)

    def on_readable():
        if result.done():
            return
        try:
            chunk = os.read(input_fd, 1)
        except InterruptedError:
            return
        except OSError:
            finish(_InputError())
            return
        if not chunk:
            finish(EOFError())
            return
        # Normally ISIG turns Ctrl+C into KeyboardInterrupt before read(2).
        # Treat a literal control byte safely too (for PTY/Docker forwarding
        # modes that deliver it as data rather than as a signal).
        if chunk == b'\x03':
            finish(KeyboardInterrupt())
            return
        if chunk == b'\x04':
            finish(EOFError())
            return
        data.extend(chunk)
        if len(data) > 4096:
            finish(_InputError())
        elif chunk in (b'\n', b'\r'):
            finish()

    try:
        try:
            # No blocking reader thread survives cancellation. Always restore
            # termios, including when add_reader itself is unsupported.
            termios.tcsetattr(input_fd, termios.TCSAFLUSH, hidden)
            changed = True
            loop.add_reader(input_fd, on_readable)
        except (OSError, termios.error, RuntimeError, NotImplementedError):
            raise _TerminalError() from None
        raw = await result
    except (EOFError, KeyboardInterrupt, _InputError):
        raise
    except (OSError, termios.error):
        raise _InputError() from None
    finally:
        loop.remove_reader(input_fd)
        if changed:
            try:
                termios.tcsetattr(input_fd, termios.TCSAFLUSH, original)
            except (OSError, termios.error):
                raise _TerminalError() from None

    try:
        value = raw.rstrip(b'\r\n').decode('utf-8')
    except (UnicodeDecodeError, AttributeError):
        raise _InputError() from None
    try:
        terminal.write('\n')
        terminal.flush()
    except (AttributeError, OSError):
        raise _TerminalError() from None
    return _validate_input(value, kind)


@contextmanager
def _native_prompts(client_type, terminal):
    """Keep the image's native authorization flow; replace only its unsafe I/O.

    Pyrogram 2.1.22 uses pyrogram.client.ainput, prints an interpolated phone
    confirmation and accepts bot tokens. All inputs are hidden and validated here;
    all other SDK output is suppressed by _quiet_sdk. EOF always escapes its loops.
    """
    if client_type.__module__ != 'pyrogram.client':
        yield  # Test doubles never need a Pyrogram import.
        return
    native = importlib.import_module('pyrogram.client')
    previous = native.ainput

    async def hidden_input(prompt='', *, hide=False):
        label, kind = _prompt_spec(prompt)
        return _validate_input(await _terminal_input(label, terminal), kind)

    native.ainput = hidden_input
    try:
        yield
    finally:
        native.ainput = previous


async def _shutdown_client(client):
    try:
        await client.stop()
        return True
    except BaseException:
        # start() may fail after opening SQLite but before initialize(); stop()
        # then raises before disconnecting. Close partial resources before cleanup.
        try:
            if getattr(client, 'is_connected', False) and not getattr(client, 'is_initialized', False):
                await client.disconnect()
            else:
                session = getattr(client, 'session', None)
                if session is not None:
                    await session.stop()
        except BaseException:
            pass
        storage = getattr(client, 'storage', None)
        if storage is not None and getattr(storage, 'conn', None) is not None:
            try:
                await storage.close()
            except BaseException:
                pass
        return False
    finally:
        executor = getattr(client, 'executor', None)
        if executor is not None:
            executor.shutdown(wait=True)


async def _authenticate(client_type, settings, directory):
    client = None
    succeeded = False
    try:
        client = client_type(name=SESSION_NAME, workdir=str(directory),
                             api_id=settings['api_id'], api_hash=settings['api_hash'],
                             proxy=settings['proxy'], hide_password=True,
                             no_updates=True, workers=1)
        await client.start()
        account = await client.get_me()
        if account is None or getattr(account, 'is_bot', None) is not False:
            raise _AuthorizationError()
        succeeded = True
    finally:
        if client is not None:
            stopped = await _shutdown_client(client)
            if succeeded and not stopped:
                raise _AuthorizationError()


def _authorize(settings, directory, replace):
    terminal = sys.stderr
    with session_lock(directory):
        # Recheck under the lock before modifying anything.
        originals = {path.name for path in _session_files(directory)}
        if (replace or _SESSION_FILES[0] not in originals) and not _is_terminal():
            raise _TerminalError()
        backup = None
        with _private_creation(), _quiet_sdk():
            async def run():
                nonlocal backup
                # This fork imports synchronous wrappers using get_event_loop().
                # Load it inside the running loop, including repeated main() calls.
                client_type = _load_client()
                if replace:
                    backup = _backup_session(directory)
                with _native_prompts(client_type, terminal):
                    await _authenticate(client_type, settings, directory)

            try:
                for path in _session_files(directory):
                    path.chmod(0o600)
                asyncio.run(run())
                for path in _session_files(directory):
                    path.chmod(0o600)
            except BaseException:
                _failed_session_cleanup(directory, originals, backup)
                raise


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        # argparse's default prints unrecognized values, including supplied secrets.
        raise _ArgumentError()


def _arguments(argv):
    parser = _Parser(description='仅在本机交互终端登录 Telegram 用户账户；不启动下载或监听。',
                     allow_abbrev=False)
    parser.add_argument('--config', default='/app/config.yaml', help='YAML 配置文件路径')
    parser.add_argument('--sessions-dir', default='/app/sessions', help='共享 sessions 目录')
    parser.add_argument('--replace-session', action='store_true',
                        help='显式备份并更换 media_downloader 用户会话，保留 bot 和其他会话')
    parser.add_argument('--check', action='store_true', help='仅离线验证配置和会话位置，不连接 Telegram')
    return parser.parse_args(argv)


def main(argv=None):
    """Run the terminal CLI, returning an integer exit code without secret output."""
    try:
        try:
            args = _arguments(argv)
        except SystemExit as exit_:
            return int(exit_.code)
        settings = _settings(args.config)
        directory = _location(args.sessions_dir)
        if args.check:
            print('离线检查通过：API 配置格式和会话位置有效；未连接 Telegram。')
            return 0
        if (args.replace_session or not (directory / _SESSION_FILES[0]).exists()) and not _is_terminal():
            raise _TerminalError()
        _authorize(settings, directory, args.replace_session)
        print('Telegram 用户会话验证成功；客户端已停止，未启动下载或监听。')
        return 0
    except _ArgumentError:
        message, code = '参数无效：仅支持 --config、--sessions-dir、--replace-session、--check。', 2
    except _ConfigError:
        message, code = '配置验证失败：请在本机检查 YAML、api_id、api_hash 和 proxy 格式。', 2
    except _LocationError:
        message, code = '会话位置验证失败：请检查目录权限与用户会话文件类型。', 2
    except _TerminalError:
        message, code = '需要用户本机交互终端：请使用终端运行（Docker 使用 -it），不要通过聊天传递登录信息。', 2
    except SessionLockError:
        message, code = '会话被占用或锁不可用：请先停止使用同一 sessions 目录的运行进程。', 3
    except _BackupError:
        message, code = '会话备份失败：未开始新登录，原会话数据已保留。', 4
    except _RecoveryError:
        message, code = '会话恢复未完成：请在本机检查私有备份，勿删除备份后重试。', 4
    except (KeyboardInterrupt, EOFError, _InputError):
        message, code = '终端登录已取消或输入不可用；未输出登录信息。', 1
    except BaseException:
        message, code = 'Telegram 用户会话验证失败；请在本机检查网络、代理或登录状态。', 1
    print(message, file=sys.stderr)
    return code


if __name__ == '__main__':
    raise SystemExit(main())
