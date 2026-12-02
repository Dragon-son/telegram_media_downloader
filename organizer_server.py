#!/usr/bin/env python3
"""Offline-only organizer administration entry point (no Telegram/session imports)."""
import argparse
import os
import sys
from pathlib import Path

from module.organizer_web import create_app
from organizer_control import ConfigStore, JobStore
from organizer_control.service import ManagementService


def build_service(config_path, state_dir, engine=None):
    """Build an offline service from explicit private paths; safe for test containers."""
    state_dir = Path(state_dir).absolute()
    state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    if engine is None:
        try:
            from organizer import OrganizerEngine
        except ImportError:
            OrganizerEngine = None
        if OrganizerEngine is not None:
            engine = OrganizerEngine(state_dir)
    config = ConfigStore(config_path, state_dir=state_dir)
    jobs = JobStore(state_dir / 'jobs.sqlite3', secrets_provider=config.secret_values)
    return ManagementService(config, engine, jobs, runtime=None, state_dir=state_dir)


def build_app(config_path, state_dir, *, cookie_secure=False):
    return create_app(build_service(config_path, state_dir), cookie_secure=cookie_secure)


def parser():
    result = argparse.ArgumentParser(description='独立离线媒体工作台：绝不连接 Telegram，不加载原版 session。')
    result.add_argument('--state-dir', default=os.environ.get('ORGANIZER_STATE_DIR', './organizer-state'),
                        help='私有状态目录（默认 ./organizer-state 或 ORGANIZER_STATE_DIR）')
    result.add_argument('--config', default=os.environ.get('ORGANIZER_CONFIG'),
                        help='开发 YAML 配置（默认 STATE_DIR/config.yaml 或 ORGANIZER_CONFIG）')
    result.add_argument('--host', default=os.environ.get('ORGANIZER_HOST', '127.0.0.1'))
    result.add_argument('--port', type=int, default=os.environ.get('ORGANIZER_PORT', '5000'))
    result.add_argument('--offline', action='store_true', default=True,
                        help='明确离线（默认且为此入口唯一模式；无 Telegram 客户端/会话）')
    result.add_argument('--cookie-secure', action='store_true',
                        default=os.environ.get('ORGANIZER_COOKIE_SECURE', '').lower() in ('1', 'true', 'yes'),
                        help='HTTPS 反向代理环境启用 Secure cookie')
    return result


def main(argv=None):
    arguments = parser()
    args = arguments.parse_args(argv)
    if not 1 <= args.port <= 65535:
        arguments.error('--port 必须在 1..65535 之间')
    state = Path(args.state_dir).absolute()
    config = Path(args.config).absolute() if args.config else state / 'config.yaml'
    service = build_service(config, state)
    app = create_app(service, cookie_secure=args.cookie_secure)
    print('Organizer 管理服务：offline，未连接 Telegram；未加载任何 Telegram session。', flush=True)
    if service.auth.setup_required():
        print('首次初始化：请从私有文件 {} 读取 bootstrap token；token 不会写入日志。'.format(service.auth.bootstrap_path), flush=True)
    if service.engine is None:
        print('整理引擎尚不可导入：插件 API 将明确返回 503；不会使用模拟引擎。', file=sys.stderr, flush=True)
    app.run(host=args.host, port=args.port, debug=False, use_reloader=False, threaded=True)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
