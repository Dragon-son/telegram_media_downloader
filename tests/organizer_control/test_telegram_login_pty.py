"""Real PTY regression tests for cancellable native terminal input."""
import asyncio
import os
import pty
import select
import sys
import termios
import textwrap
import time

from organizer_control import telegram_login as login


_CHILD = textwrap.dedent(
    """
    import asyncio
    import os
    import sys
    import termios
    from pathlib import Path
    from organizer_control import telegram_login as login

    sessions = Path(sys.argv[1])
    beats = 0

    async def run():
        global beats
        async def heartbeat():
            global beats
            while True:
                beats += 1
                await asyncio.sleep(0.02)

        pulse = asyncio.create_task(heartbeat())
        try:
            with login.session_lock(sessions):
                await login._terminal_input(
                    'Enter phone number or bot token: ', sys.stderr)
        except (EOFError, KeyboardInterrupt, login._InputError):
            pass
        finally:
            pulse.cancel()
            await asyncio.gather(pulse, return_exceptions=True)

    try:
        asyncio.run(run())
    except (KeyboardInterrupt, EOFError):
        # SIGINT is translated by asyncio.run after it cancels the main task.
        pass
    echo = bool(termios.tcgetattr(sys.stdin.fileno())[3] & termios.ECHO)
    try:
        with login.session_lock(sessions):
            lock_released = True
    except Exception:
        lock_released = False
    print(f'HEARTBEATS={beats} ECHO_RESTORED={int(echo)} '
          f'LOCK_RELEASED={int(lock_released)}', flush=True)
    raise SystemExit(0 if echo and lock_released and beats else 9)
    """
)


def _read_until(fd, marker, timeout=5):
    received = bytearray()
    deadline = time.monotonic() + timeout
    while marker not in received and time.monotonic() < deadline:
        ready, _, _ = select.select([fd], [], [], 0.05)
        if not ready:
            continue
        try:
            chunk = os.read(fd, 4096)
        except OSError:
            break
        if not chunk:
            break
        received.extend(chunk)
    return bytes(received)


def _run_cancel_case(tmp_path, control):
    pid, fd = pty.fork()
    if pid == 0:
        os.execl(
            sys.executable, sys.executable, '-c', _CHILD,
            str(tmp_path / 'sessions'))
    try:
        marker = '请输入 Telegram 手机号'.encode()
        output = _read_until(fd, marker)
        assert marker in output
        time.sleep(0.15)  # Let the loop heartbeat while input is pending.
        os.write(fd, control)
        output += _read_until(fd, b'ECHO_RESTORED=', timeout=3)
        waited, status = os.waitpid(pid, 0)
        assert waited == pid
        assert os.waitstatus_to_exitcode(status) == 0
        assert b'ECHO_RESTORED=1' in output
        assert b'LOCK_RELEASED=1' in output
        assert b'HEARTBEATS=' in output
    finally:
        try:
            os.close(fd)
        except OSError:
            pass
        try:
            os.kill(pid, 9)
        except ProcessLookupError:
            pass


def test_real_pty_sigint_is_bounded_restores_terminal_and_releases_lock(tmp_path):
    _run_cancel_case(tmp_path, b'\x03')


def test_real_pty_eof_is_bounded_restores_terminal_and_releases_lock(tmp_path):
    _run_cancel_case(tmp_path, b'\x04')
