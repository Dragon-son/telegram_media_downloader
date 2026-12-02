#!/usr/bin/env python3
"""Live-default organizer launcher, with explicit offline and local-login modes.

Importing this module never opens a Telegram session or changes runtime state.
"""
import argparse
import asyncio
import json
import os
from pathlib import Path
import signal
import sqlite3
import sys
import threading
import time


class _SafeParser(argparse.ArgumentParser):
    def error(self, message):
        # Rejected arguments can themselves be credentials; never echo argv.
        self.print_usage(sys.stderr)
        self.exit(2, '参数无效；请使用 --help 查看支持的选项。\n')


def parser():
    result = _SafeParser(description='Telegram 媒体工作台（默认连接 Telegram）', allow_abbrev=False)
    default_config = '/config/config.yaml' if Path('/config/config.yaml').is_file() else '/app/config.yaml'
    result.add_argument('--config', default=os.environ.get('TDL_CONFIG', default_config))
    result.add_argument('--data', help='下载进度文件，默认与 config.yaml 同目录的 data.yaml')
    result.add_argument('--state-dir', default=os.environ.get('TDL_ORGANIZER_STATE_DIR'))
    result.add_argument('--sessions-dir', default='/app/sessions')
    modes = result.add_mutually_exclusive_group()
    modes.add_argument('--offline', action='store_true', help='显式离线管理，不读取 Telegram session')
    modes.add_argument('--login', action='store_true', help='仅在本机终端登录，不启动下载或监听')
    modes.add_argument('--check', action='store_true', help='离线检查登录配置，不连接 Telegram')
    result.add_argument('--replace-session', action='store_true', help='配合 --login，备份并更换用户会话')
    result.add_argument('--host', help='Web 绑定地址；live 模式缺省沿用配置')
    result.add_argument('--port', type=int, help='Web 端口；live 模式缺省沿用配置')
    return result


def session_authorized(file):
    """Inspect only authorization presence; never print or export account data."""
    file = Path(file)
    if not file.is_file():
        return False
    try:
        with sqlite3.connect(file.resolve().as_uri() + '?mode=ro', uri=True) as db:
            row = db.execute('SELECT user_id FROM sessions LIMIT 1').fetchone()
        return bool(row and row[0])
    except (OSError, sqlite3.Error):
        return False


class RuntimeHealth:
    """Private health evidence; no usernames, phone numbers or auth keys."""
    def __init__(self, downloader, state_dir, sessions_dir):
        self.downloader = downloader
        self.state_dir = Path(state_dir)
        self.sessions_dir = Path(sessions_dir)
        self.path = self.state_dir / 'runtime-health.json'
        self.finished = threading.Event()
        self.thread = None
        self.account_verified = None
        self.probe_error = None

    def write(self, value):
        self.state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        value = dict(value, updated_unix=time.time())
        temporary = self.path.with_suffix('.next')
        fd = os.open(temporary, os.O_CREAT | os.O_TRUNC | os.O_WRONLY, 0o600)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, 'w', encoding='utf-8') as handle:
                json.dump(value, handle, ensure_ascii=False)
                handle.flush()
                os.fsync(handle.fileno())
            fd = None
            os.replace(temporary, self.path)
        finally:
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass

    async def verify_account(self, runtime):
        me = await asyncio.wait_for(runtime.client.get_me(), timeout=20)
        file = self.sessions_dir / 'media_downloader.session'
        with sqlite3.connect(file.resolve().as_uri() + '?mode=ro', uri=True) as db:
            row = db.execute('SELECT user_id FROM sessions LIMIT 1').fetchone()
        return bool(row and row[0]) and me.id == row[0]

    def monitor(self):
        while not self.finished.is_set():
            runtime = getattr(self.downloader, '_organizer_runtime', None)
            value = {'account_verified': self.account_verified, 'probe_error': self.probe_error,
                     'bot_required': bool(self.downloader.app.bot_token), 'bot_connected': False,
                     'bot_initialized': False, 'runtime': None, 'ready': False}
            try:
                if runtime is not None:
                    value['runtime'] = runtime.status()
                    if runtime.running and self.account_verified is None:
                        future = asyncio.run_coroutine_threadsafe(
                            self.verify_account(runtime), self.downloader.app.loop)
                        try:
                            self.account_verified = future.result(timeout=25)
                        except Exception as error:
                            future.cancel()
                            self.probe_error = type(error).__name__
                            self.account_verified = False
                        value['account_verified'] = self.account_verified
                        value['probe_error'] = self.probe_error
                from module.bot import _bot
                if _bot.bot is not None:
                    value['bot_connected'] = bool(getattr(_bot.bot, 'is_connected', False))
                    value['bot_initialized'] = bool(getattr(_bot.bot, 'is_initialized', False))
                status = value['runtime'] or {}
                value['ready'] = bool(status.get('running') and status.get('worker_alive')
                                      and status.get('poller_alive') and self.account_verified is True
                                      and not status.get('last_error')
                                      and (not value['bot_required'] or
                                           (value['bot_connected'] and value['bot_initialized'])))
                self.write(value)
            except Exception as error:
                try:
                    self.write({'ready': False, 'probe_error': type(error).__name__,
                                'account_verified': self.account_verified, 'runtime': None})
                except OSError:
                    pass
            self.finished.wait(2)

    def start(self):
        self.write({'ready': False, 'account_verified': None, 'runtime': None})
        self.thread = threading.Thread(target=self.monitor, name='private-runtime-health', daemon=True)
        self.thread.start()

    def stop(self):
        self.finished.set()
        if self.thread is not None:
            self.thread.join(timeout=3)
        self.write({'ready': False, 'account_verified': self.account_verified,
                    'runtime': None, 'stopped': True})


def run_live(args):
    config = Path(args.config).absolute()
    sessions = Path(args.sessions_dir).absolute()
    state = Path(args.state_dir).absolute() if args.state_dir else config.parent / 'organizer-state'
    if not config.is_file():
        print('配置文件不存在；请挂载 config.yaml 后启动。', file=sys.stderr)
        return 2
    if not session_authorized(sessions / 'media_downloader.session'):
        if not sys.stdin.isatty():
            print('需要 Telegram 登录。请在本机终端执行 docker compose run --rm -it '
                  'telegram_media_downloader python organizer_entrypoint.py --login；'
                  '不要通过聊天发送验证码或两步验证密码。', file=sys.stderr)
            return 2
        # The same protected login path serves both explicit --login and first
        # foreground startup. Complete its own lock before taking the live lock.
        from organizer_control.telegram_login import main as login_main
        result = login_main(['--config', str(config), '--sessions-dir', str(sessions)])
        if result != 0:
            return result
        if not session_authorized(sessions / 'media_downloader.session'):
            print('登录未生成已授权会话；请重新执行 --login。', file=sys.stderr)
            return 2
    from organizer_control.telegram_login import session_lock
    try:
        with session_lock(sessions):
            import media_downloader as downloader
            downloader.app.config_file = str(config)
            downloader.app.app_data_file = str(Path(args.data).absolute() if args.data else config.parent / 'data.yaml')
            downloader.app.session_file_path = str(sessions)
            os.environ['TDL_ORGANIZER_RUNTIME'] = '1'
            os.environ['TDL_ORGANIZER_STATE_DIR'] = str(state)
            if not downloader._check_config():
                return 2
            if args.host:
                downloader.app.web_host = args.host
            if args.port:
                downloader.app.web_port = args.port
            original = downloader.HookClient
            class ExistingSessionClient(original):
                async def authorize(self):
                    # Live service never offers an unprotected second login or
                    # accepts a bot token in place of the configured user account.
                    raise RuntimeError('Telegram 会话需要重新授权；请先停止服务，再使用 -it --login 登录')
            downloader.HookClient = ExistingSessionClient
            health = RuntimeHealth(downloader, state, sessions)
            old_signal = None
            if threading.current_thread() is threading.main_thread():
                old_signal = signal.signal(signal.SIGTERM, _interrupt)
            try:
                health.start()
                downloader.main()
            finally:
                health.stop()
                downloader.HookClient = original
                if old_signal is not None:
                    signal.signal(signal.SIGTERM, old_signal)
    except KeyboardInterrupt:
        return 130
    except Exception as error:
        # Exception strings may contain provider credentials; never emit them here.
        print('Telegram 启动失败（{}）；检查配置、会话占用或在本机终端重新登录。'.format(
            type(error).__name__), file=sys.stderr)
        return 2
    # main() has saved progress, and the health monitor and session lock have
    # both been released. Re-exec the original launcher without exiting PID 1.
    if getattr(downloader.app, 'restart_requested', False):
        downloader._restart_process()
    return 0


def _interrupt(signum, frame):
    raise KeyboardInterrupt


def main(argv=None):
    arguments = parser()
    args = arguments.parse_args(argv)
    if args.port is not None and not 1 <= args.port <= 65535:
        arguments.error('--port 必须在 1..65535 之间')
    if args.replace_session and not args.login:
        arguments.error('--replace-session 只能配合 --login 显式使用')
    if args.login or args.check:
        from organizer_control.telegram_login import main as login_main
        forwarded = ['--config', args.config, '--sessions-dir', args.sessions_dir]
        if args.replace_session:
            forwarded.append('--replace-session')
        if args.check:
            forwarded.append('--check')
        return login_main(forwarded)
    if args.offline:
        from organizer_server import main as offline_main
        state = args.state_dir or str(Path(args.config).absolute().parent / 'organizer-state')
        return offline_main(['--offline', '--config', args.config, '--state-dir', state,
                             '--host', args.host or '127.0.0.1', '--port', str(args.port or 5000)])
    return run_live(args)


if __name__ == '__main__':
    raise SystemExit(main())
