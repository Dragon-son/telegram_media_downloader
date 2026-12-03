"""Independent authenticated organizer UI/API; never imports legacy sessions or clients."""
import hmac
import io
import json
import secrets
import threading
import time
from datetime import timedelta
from pathlib import Path

from flask import Flask, jsonify, render_template, request, send_file, session
from jinja2 import TemplateNotFound
from werkzeug.exceptions import HTTPException

from organizer_control.auth import ForbiddenError
from organizer_control.errors import AuthorizationError, ConflictError, ControlError, NotFoundError, ValidationError
from organizer_control.persistence import sanitize
from organizer_control.service import ManagementService

PREFIX = '/api/organizer'


def create_app(service: ManagementService, *, cookie_secure=False):
    """Return an isolated Flask app. Runtime lifecycle belongs to the caller."""
    module_root = Path(__file__).resolve().parent
    app = Flask(__name__, template_folder=str(module_root / 'templates'), static_folder=str(module_root / 'static'))
    app.config.update(SECRET_KEY=service.auth.session_secret, SESSION_COOKIE_NAME='organizer_session',
                      SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE='Strict',
                      SESSION_COOKIE_SECURE=bool(cookie_secure), SESSION_COOKIE_PATH='/',
                      PERMANENT_SESSION_LIFETIME=timedelta(hours=8),
                      MAX_CONTENT_LENGTH=512 * 1024, DEBUG=False, TESTING=False)
    app.json.ensure_ascii = False
    app.extensions['organizer_service'] = service
    failures, failure_lock = {}, threading.Lock()
    restart_lock = threading.Lock()
    restart_state = {'requested': False}
    process_instance_id = secrets.token_urlsafe(18)

    def authenticated():
        fingerprint = session.get('auth_fingerprint')
        return bool(session.get('authenticated') and isinstance(fingerprint, str) and
                    hmac.compare_digest(fingerprint, service.auth.fingerprint()))

    def csrf():
        if not session.get('csrf_token'):
            session['csrf_token'] = secrets.token_urlsafe(32)
        return session['csrf_token']

    def auth_payload():
        return {'authenticated': authenticated(), 'setup_required': service.auth.setup_required(), 'csrf_token': csrf()}

    def establish_session():
        session.clear()
        session['authenticated'] = True
        session['auth_fingerprint'] = service.auth.fingerprint()
        session.permanent = True
        return auth_payload()

    def body():
        value = request.get_json() if request.content_length else {}
        if not isinstance(value, dict):
            raise ValidationError('请求必须是 JSON 对象')
        return value

    def integer_arg(key, default):
        value = request.args.get(key)
        if value is None:
            return default
        try:
            return int(value)
        except (ValueError, TypeError) as exc:
            raise ValidationError(key + ' 必须是整数') from exc

    def limit_login():
        address, current = request.remote_addr or 'unknown', time.monotonic()
        with failure_lock:
            values = [stamp for stamp in failures.get(address, []) if stamp > current - 300]
            failures[address] = values
            if len(values) >= 10:
                error = ControlError('登录失败过多，请稍后重试')
                error.status_code = 429
                raise error

    @app.before_request
    def api_security():
        if not request.path.startswith(PREFIX):
            return None
        public = request.path == PREFIX + '/status' and request.method == 'GET'
        auth_action = request.path in (PREFIX + '/auth/setup', PREFIX + '/auth/login') and request.method == 'POST'
        if not public and not auth_action and not authenticated():
            raise AuthorizationError('请先登录管理界面')
        if request.method not in ('GET', 'HEAD', 'OPTIONS'):
            if not request.is_json and not (request.method == 'DELETE' and not request.content_length):
                error = ControlError('写入请求必须使用 application/json')
                error.status_code = 415
                raise error
            token = request.headers.get('X-CSRF-Token', '')
            expected = session.get('csrf_token', '')
            if not expected or not isinstance(token, str) or not hmac.compare_digest(expected.encode('utf-8'), token.encode('utf-8')):
                raise ForbiddenError('CSRF 校验失败，请刷新页面后重试')
            # Public reverse-proxy origins may differ from the internal scheme/host.
            # Session authentication, JSON content type and CSRF remain mandatory.
        return None

    @app.after_request
    def security_headers(response):
        response.headers['X-Content-Type-Options'] = 'nosniff'
        response.headers['X-Frame-Options'] = 'DENY'
        response.headers['Referrer-Policy'] = 'same-origin'
        response.headers['Content-Security-Policy'] = "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; font-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'self'; form-action 'self'"
        if request.path.startswith(PREFIX) or request.path == '/':
            response.headers['Cache-Control'] = 'no-store'
        return response

    @app.errorhandler(Exception)
    def json_error(exc):
        if isinstance(exc, ControlError):
            status, message = exc.status_code, str(exc)
        elif isinstance(exc, HTTPException):
            status, message = exc.code or 500, exc.description
        elif isinstance(exc, (KeyError, FileNotFoundError, IndexError)):
            status, message = 404, '请求的对象或版本不存在'
        elif isinstance(exc, FileExistsError):
            status, message = 409, '对象已存在'
        elif isinstance(exc, ValueError):
            conflict = type(exc).__name__ == 'VersionConflictError' or any(s in str(exc).lower() for s in ('version conflict', 'already exists', 'another editor', 'changed on disk'))
            status, message = (409 if conflict else 400), str(exc)
        else:
            status, message = 500, '内部错误；请查看脱敏事件日志'
            try:
                service.jobs.log('error', type(exc).__name__ + ': ' + str(exc))
            except Exception:
                pass
        return jsonify(error=sanitize(message, service.config.secret_values())), status

    @app.route('/')
    def root():
        try:
            return render_template('organizer.html')
        except TemplateNotFound:
            return jsonify(error='organizer.html 尚未安装'), 503

    @app.route(PREFIX + '/status')
    def status():
        result = auth_payload()
        result.update(process_instance_id=process_instance_id, restarting=restart_state['requested'])
        if result['authenticated']:
            result.update(service.status())
        return jsonify(result)

    @app.route(PREFIX + '/auth/setup', methods=['POST'])
    def setup():
        limit_login()
        value = body()
        try:
            service.auth.setup(value.get('setup_token'), value.get('password'))
        except ForbiddenError:
            with failure_lock:
                failures.setdefault(request.remote_addr or 'unknown', []).append(time.monotonic())
            raise
        service.jobs.log('info', '管理员初始化完成（凭据不记录）')
        return jsonify(establish_session())

    @app.route(PREFIX + '/auth/login', methods=['POST'])
    def login():
        limit_login()
        value = body()
        try:
            service.auth.login(value.get('password'))
        except AuthorizationError:
            with failure_lock:
                failures.setdefault(request.remote_addr or 'unknown', []).append(time.monotonic())
            raise
        with failure_lock:
            failures.pop(request.remote_addr or 'unknown', None)
        service.jobs.log('info', '管理员已登录')
        return jsonify(establish_session())

    @app.route(PREFIX + '/auth/logout', methods=['POST'])
    def logout():
        body()
        session.clear()
        return jsonify(auth_payload())

    @app.route(PREFIX + '/settings', methods=['GET', 'PUT'])
    def settings():
        if request.method == 'GET':
            return jsonify(service.config.read_settings())
        value = body()
        revision = value.pop('revision', None)
        patch = value['settings'] if set(value) == {'settings'} else value
        result = service.config.update_settings(patch, revision)
        # Preserve this authenticated editor after a credential rotation; other sessions fail the new fingerprint.
        session['auth_fingerprint'] = service.auth.fingerprint()
        service.jobs.log('info', '保存项目设置；需重启字段: ' + ', '.join(result['restart_required']))
        return jsonify(result)

    @app.route(PREFIX + '/restart', methods=['POST'])
    def restart_program():
        body()
        runtime = service.runtime
        runner = getattr(runtime, 'legacy_app', None) if runtime is not None else None
        if runner is None or not hasattr(runner, 'restart_requested'):
            return jsonify(error='当前运行模式不支持从网页重启程序。'), 503
        with restart_lock:
            if restart_state['requested']:
                return jsonify(restarting=True, already_requested=True,
                               process_instance_id=process_instance_id), 202
            runner.restart_requested = True
            restart_state['requested'] = True
        try:
            service.jobs.log('warning', '管理员请求通过网页重启程序并应用设置（不重启容器）')
        except Exception:
            pass
        return jsonify(restarting=True, already_requested=False,
                       process_instance_id=process_instance_id), 202

    @app.route(PREFIX + '/channels', methods=['GET', 'POST'])
    def channels():
        if request.method == 'GET':
            return jsonify(channels=service.safe(service.config.channels()), revision=service.config.read_settings()['revision'])
        value = body()
        revision = value.pop('revision', None)
        channel = service.save_channel(value, revision=revision)
        return jsonify(channel=service.safe(channel), revision=service.config.read_settings()['revision']), 201

    @app.route(PREFIX + '/channels/<identifier>', methods=['GET', 'PUT', 'DELETE'])
    def channel_detail(identifier):
        if request.method == 'GET':
            found = next((c for c in service.config.channels() if c['id'] == identifier), None)
            if found is None:
                raise NotFoundError('频道不存在')
            return jsonify(channel=service.safe(found))
        value = body()
        revision = value.pop('revision', None)
        if request.method == 'DELETE':
            service.delete_channel(identifier, revision)
            return jsonify(deleted=True, id=identifier)
        return jsonify(channel=service.safe(service.save_channel(value, identifier, revision)), revision=service.config.read_settings()['revision'])

    @app.route(PREFIX + '/channels/<identifier>/backfill', methods=['POST'])
    def channel_backfill(identifier):
        return jsonify(job=service.safe(service.backfill(identifier, body()))), 202

    @app.route(PREFIX + '/plugins', methods=['GET', 'POST'])
    def plugins():
        if request.method == 'GET':
            return jsonify(plugins=service.plugins())
        return jsonify(plugin=service.create_plugin(body())), 201

    @app.route(PREFIX + '/plugins/validate', methods=['POST'])
    def plugin_validate():
        return jsonify(service.validate_plugin(body().get('code')))

    @app.route(PREFIX + '/plugins/<identifier>', methods=['GET', 'PUT', 'DELETE'])
    def plugin_detail(identifier):
        if request.method == 'GET':
            return jsonify(plugin=service.get_plugin(identifier))
        if request.method == 'DELETE':
            body()
            service.delete_plugin(identifier)
            return jsonify(deleted=True, id=identifier)
        return jsonify(plugin=service.update_plugin(identifier, body()))

    @app.route(PREFIX + '/plugins/<identifier>/rename', methods=['POST'])
    def plugin_rename(identifier):
        return jsonify(plugin=service.rename_plugin(identifier, body()))

    @app.route(PREFIX + '/plugins/<identifier>/rollback', methods=['POST'])
    def plugin_rollback(identifier):
        return jsonify(plugin=service.rollback_plugin(identifier, body().get('version')))

    @app.route(PREFIX + '/plugins/<identifier>/preview', methods=['POST'])
    def plugin_preview(identifier):
        return jsonify(service.preview(identifier, body()))

    @app.route(PREFIX + '/routing/preview', methods=['POST'])
    def routing_preview():
        return jsonify(service.safe(service.routing_preview(body())))

    @app.route(PREFIX + '/plugin-packages', methods=['GET'])
    def plugin_packages():
        return jsonify(packages=service.plugin_packages())

    @app.route(PREFIX + '/plugin-packages/<identifier>/assets/<path:asset_path>', methods=['GET'])
    def plugin_package_asset(identifier, asset_path):
        package = service.plugin_package(identifier)
        try:
            asset = package.asset(asset_path)
        except (ValueError, FileNotFoundError) as exc:
            raise NotFoundError('插件包资源不存在') from exc
        response = send_file(asset, conditional=False, max_age=0, etag=False)
        if asset.suffix.lower() == '.js':
            response.mimetype = 'text/javascript'
        elif asset.suffix.lower() == '.css':
            response.mimetype = 'text/css'
        else:
            raise NotFoundError('插件包资源不在允许范围内')
        return response

    @app.route(PREFIX + '/plugin-packages/<identifier>/settings', methods=['GET', 'PUT'])
    def plugin_package_settings(identifier):
        if request.method == 'GET':
            return jsonify(service.plugin_settings(identifier))
        value = body()
        if set(value) != {'options', 'revision'} or not isinstance(value.get('options'), dict):
            raise ValidationError('插件设置必须包含 options 对象与 revision')
        spec = {'options': value['options'], 'expected_revision': value['revision']}
        return jsonify(service.save_plugin_settings(identifier, spec))

    @app.route(PREFIX + '/jobs')
    def jobs():
        return jsonify(service.safe(service.list_jobs(status=request.args.get('status') or None,
                                                     limit=integer_arg('limit', 100),
                                                     offset=integer_arg('offset', 0),
                                                     group_by=request.args.get('group_by'))))

    @app.route(PREFIX + '/jobs/<identifier>')
    def job_detail(identifier):
        return jsonify(job=service.safe(service.jobs.get(identifier)))

    @app.route(PREFIX + '/jobs/<identifier>/retry', methods=['POST'])
    def job_retry(identifier):
        body()
        return jsonify(job=service.safe(service.retry(identifier))), 202

    @app.route(PREFIX + '/jobs/<identifier>/cancel', methods=['POST'])
    def job_cancel(identifier):
        body()
        return jsonify(job=service.safe(service.cancel_job(identifier))), 202

    @app.route(PREFIX + '/archives')
    def archives():
        query = {}
        if len(request.query_string) > 16384:
            raise ValidationError('归档查询参数过长')
        allowed = {'q', 'search_field', 'sort', 'direction', 'source_types', 'source_ids', 'plugin_ids', 'rule_ids', 'plugin_filters', 'limit', 'offset'}
        if set(request.args) - allowed:
            raise ValidationError('不支持的归档查询参数')
        for key in ('q', 'search_field', 'sort', 'direction'):
            if key in request.args:
                if len(request.args.getlist(key)) != 1:
                    raise ValidationError('重复的归档查询参数')
                query[key] = request.args[key]
        for key in ('source_types', 'source_ids', 'plugin_ids', 'rule_ids'):
            if key in request.args:
                query[key] = request.args.getlist(key)
        if 'plugin_filters' in request.args:
            if len(request.args.getlist('plugin_filters')) != 1:
                raise ValidationError('重复的插件筛选参数')
            try:
                query['plugin_filters'] = json.loads(request.args['plugin_filters'])
            except (ValueError, RecursionError) as exc:
                raise ValidationError('无效插件筛选 JSON') from exc
        return jsonify(service.archives(limit=integer_arg('limit', None), offset=integer_arg('offset', 0), query=query))

    @app.route(PREFIX + '/archive-options')
    def archive_options():
        return jsonify(service.safe(service.archive_options()))

    @app.route(PREFIX + '/archive-actions/preview')
    def archive_action_preview():
        return jsonify(service.safe(service.archive_action_preview(request.args.get('plugin_id'), request.args.get('action'))))

    @app.route(PREFIX + '/plugin-packages/<identifier>/archive-actions/<action>', methods=['POST'])
    def start_archive_action(identifier, action):
        return jsonify(task=service.safe(service.start_archive_action(identifier, action, body()))), 202

    @app.route(PREFIX + '/archive-actions')
    def archive_actions():
        return jsonify(service.safe(service.archive_actions.list()))

    @app.route(PREFIX + '/archive-actions/<identifier>')
    def archive_action_status(identifier):
        return jsonify(task=service.safe(service.archive_actions.get(identifier)))

    @app.route(PREFIX + '/archive-actions/<identifier>/cancel', methods=['POST'])
    def cancel_archive_action(identifier):
        if body():
            raise ValidationError('取消任务不接受额外参数')
        return jsonify(task=service.safe(service.archive_actions.cancel(identifier)))

    @app.route(PREFIX + '/archives/<identifier>/<int:index>/reactions', methods=['POST'])
    def refresh_archive_reactions(identifier, index):
        body()
        return jsonify(service.refresh_archive_reactions(identifier, index))

    @app.route(PREFIX + '/archive-items/<archive_id>/actions/<action>', methods=['POST'])
    def archive_item_action(archive_id, action):
        return jsonify(service.archive_action(archive_id, action, body()))

    @app.route(PREFIX + '/archive-items/<archive_id>', methods=['DELETE'])
    def delete_archive_item(archive_id):
        return jsonify(service.delete_archive_item(archive_id, body()))

    @app.route(PREFIX + '/archives/<identifier>/<int:index>', methods=['DELETE'])
    def delete_archive(identifier, index):
        return jsonify(service.delete_archive(identifier, index, body()))

    @app.route(PREFIX + '/archives/<identifier>/<int:index>/poster')
    def poster(identifier, index):
        data, mimetype = service.poster(identifier, index)
        return send_file(io.BytesIO(data), mimetype=mimetype, as_attachment=False, max_age=0)

    @app.route(PREFIX + '/downloads')
    def downloads():
        return jsonify(service.downloads())

    @app.route(PREFIX + '/downloads/state', methods=['POST'])
    def download_state():
        return jsonify(service.set_download_state(body().get('state')))

    @app.route(PREFIX + '/events')
    def events():
        return jsonify(service.jobs.events(limit=integer_arg('limit', 100), offset=integer_arg('offset', 0), since=request.args.get('since')))

    return app


create_organizer_app = create_app
