"""Bounded acceptance checks against the real isolated HTTP management service.

Credentials and session cookies stay in private local files, never stdout.
This deliberately does not connect to Telegram or operate production services.
"""
import argparse
import http.cookiejar
import json
import os
from pathlib import Path
import secrets
import urllib.error
import urllib.request


def main():
    args_parser = argparse.ArgumentParser(description=__doc__)
    args_parser.add_argument('--url', required=True)
    args_parser.add_argument('--state-dir', required=True)
    args_parser.add_argument('--artifacts-dir', required=True)
    args_parser.add_argument('--emby-plugin', type=Path,
                             help='Private local Emby rule used only for isolated acceptance; never stored in the repository')
    args_parser.add_argument('--upgrade-stock-emby', action='store_true',
                             help='Explicitly upgrade only the supplied previous stock naming rule, never customized code')
    args_parser.add_argument('--verify-range-guards', action='store_true',
                             help='Check that invalid ranges persist no jobs in the offline service')
    args = args_parser.parse_args()
    url = args.url.rstrip('/')
    state, artifacts = Path(args.state_dir), Path(args.artifacts_dir)
    artifacts.mkdir(parents=True, exist_ok=True, mode=0o700)
    password_path = artifacts / 'acceptance-admin.password'
    jar_path = artifacts / 'acceptance.cookies'
    jar = http.cookiejar.MozillaCookieJar(str(jar_path))
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
    csrf = None
    checks = []

    def call(path, method='GET', data=None, expected=200, with_csrf=True):
        headers = {'Accept': 'application/json'}
        payload = None if data is None else json.dumps(data).encode()
        if data is not None:
            headers['Content-Type'] = 'application/json'
        if csrf and with_csrf:
            headers['X-CSRF-Token'] = csrf
        request = urllib.request.Request(url + '/api/organizer' + path, data=payload, headers=headers, method=method)
        try:
            response = opener.open(request, timeout=20)
            status, result = response.status, json.load(response)
        except urllib.error.HTTPError as error:
            status, result = error.code, json.load(error)
        assert status == expected, (method, path, status, result)
        checks.append({'method': method, 'path': path, 'http_status': status})
        return result

    public = call('/status')
    csrf = public['csrf_token']
    call('/channels', expected=401)
    if public['setup_required']:
        password = secrets.token_urlsafe(32)
        password_path.write_text(password, encoding='utf-8')
        os.chmod(password_path, 0o600)
        auth = call('/auth/setup', 'POST', {'setup_token': (state / 'bootstrap.token').read_text().strip(), 'password': password})
    else:
        password = password_path.read_text()
        auth = call('/auth/login', 'POST', {'password': password})
    assert auth['authenticated']
    csrf = auth['csrf_token']
    status = call('/status')
    assert status['runtime']['connected'] is False
    assert status['runtime']['mode'] == 'offline'
    call('/channels', 'POST', {'chat_id': '@must_not_create_without_csrf'}, expected=403, with_csrf=False)
    for endpoint, envelope in [('/channels', 'channels'), ('/plugins', 'plugins'), ('/jobs', 'jobs'), ('/archives', 'archives'), ('/downloads', 'downloads'), ('/events', 'events')]:
        assert envelope in call(endpoint), endpoint
    settings = call('/settings')
    revision = settings['revision']
    updated = call('/settings', 'PUT', {'settings': {'log_level': 'INFO'}, 'revision': revision})
    assert updated['settings']['log_level'] == 'INFO'
    assert call('/settings')['settings']['log_level'] == 'INFO'
    plugins = call('/plugins')['plugins']
    emby = next((plugin for plugin in plugins if plugin.get('id') == 'emby'), None)
    if emby is None:
        if args.emby_plugin is None:
            raise RuntimeError('No Emby plugin is installed; pass --emby-plugin with a private local rule for this acceptance check')
        code = args.emby_plugin.read_text(encoding='utf-8')
        emby = call('/plugins', 'POST', {
            'id': 'emby', 'name': 'Emby 电影归档', 'filename': 'emby.py', 'code': code,
        }, expected=201)['plugin']
    original = call('/plugins/emby')['plugin']
    stock_rule_update = 'not_requested'
    if args.upgrade_stock_emby:
        if args.emby_plugin is None:
            raise RuntimeError('--upgrade-stock-emby requires --emby-plugin because the repository has no built-in Emby rule')
        current_default = args.emby_plugin.read_text(encoding='utf-8')
        previous_default = current_default.replace(
            '        # The helper bounds the stem to 180 UTF-8 bytes, leaving room for the\n'
            "        # original extension within the executor's 240-byte component limit.\n"
            '        video_name = safe_component(item["title"], "未命名作品") + extension\n', '').replace(
                '{"path": video_name,', '{"path": "movie" + extension,')
        assert current_default != previous_default, 'Stock upgrade guard requires the known title-naming default'
        if original['code'] == current_default:
            stock_rule_update = 'already_current'
        elif original['code'] == previous_default:
            upgraded = call('/plugins/emby', 'PUT', {'code': current_default, 'expected_version': original['version']})['plugin']
            original = call('/plugins/emby')['plugin']
            assert original['code'] == current_default and original['version'] == upgraded['version']
            stock_rule_update = 'upgraded_exact_previous_default'
        else:
            raise AssertionError('Customized development Emby rule preserved; explicit merge required')
    identifier = 'local-http-acceptance-' + secrets.token_hex(3)
    plugin = call('/plugins', 'POST', {'id': identifier, 'name': 'HTTP验收规则', 'filename': identifier + '.py', 'code': original['code']}, expected=201)['plugin']
    assert call('/plugins/' + identifier)['plugin']['id'] == identifier
    renamed = call('/plugins/' + identifier + '/rename', 'POST', {'name': 'HTTP验收规则（已重命名）', 'filename': identifier + '-renamed.py'})['plugin']
    assert renamed['id'] == identifier
    assert call('/plugins/' + identifier)['plugin']['filename'].endswith('-renamed.py')
    assert call('/plugins/validate', 'POST', {'code': original['code']})['valid']
    preview = call('/plugins/' + identifier + '/preview', 'POST', {'chat_id': 'local-acceptance', 'message_id': 1, 'caption': '日常\n\n社区作者： #小智\n\n日常玩耍。。。', 'media': [{'id': '1', 'type': 'photo', 'file_name': 'poster.jpg'}, {'id': '2', 'type': 'video', 'file_name': 'sample.mp4'}]})
    assert preview['metadata']['author'] == '小智', preview
    channel = call('/channels', 'POST', {'chat_id': '@local_http_acceptance', 'title': '本地HTTP验收（未连接Telegram）', 'enabled': False, 'listen': False, 'organizer': identifier, 'authors': ['小智'], 'output_dir': '/downloads/http-acceptance'}, expected=201)['channel']
    channel_id = channel['id']
    saved = call('/channels/' + channel_id)['channel']
    assert saved['organizer'] == identifier and saved['authors'] == ['小智'] and saved['enabled'] is False
    edited = call('/channels/' + channel_id, 'PUT', {'title': '本地HTTP验收（保存已验证）'})['channel']
    assert edited['id'] == channel_id
    assert call('/channels/' + channel_id)['channel']['title'] == edited['title']
    if args.verify_range_guards:
        enabled = call('/channels/' + channel_id, 'PUT', {'enabled': True, 'listen': False})['channel']
        readback = call('/channels/' + channel_id)['channel']
        assert enabled['enabled'] is True and readback['enabled'] is True and readback['listen'] is False
        assert readback['startup_history_policy'] == 'explicit_only'
        previous_total = call('/jobs')['total']
        for invalid in ({}, {'limit': 5}, {'start_id': 0}, {'end_id': -1},
                        {'date_start': ''}, {'date_start': 'not-a-date'},
                        {'date_start': '2026-12-01T12:00:00Z', 'date_end': '2026-12-01T11:00:00Z'}):
            assert 'error' in call('/channels/' + channel_id + '/backfill', 'POST', invalid, expected=400)
        assert call('/jobs')['total'] == previous_total, 'Rejected ranges must create no jobs'
    call('/channels/' + channel_id, 'DELETE')
    assert all(c['id'] != channel_id for c in call('/channels')['channels'])
    call('/plugins/' + identifier, 'DELETE')
    assert all(p['id'] != identifier for p in call('/plugins')['plugins'])
    jar.save(ignore_discard=True, ignore_expires=True)
    os.chmod(jar_path, 0o600)
    cookies = [{'name': c.name, 'value': c.value, 'domain': c.domain, 'path': c.path, 'httpOnly': True, 'sameSite': 'Strict', 'secure': c.secure} for c in jar]
    cookie_json = artifacts / 'browser-session.json'
    cookie_json.write_text(json.dumps(cookies), encoding='utf-8')
    os.chmod(cookie_json, 0o600)
    report = {'passed': True, 'source': 'real_isolated_http_service', 'url': url, 'checks': checks, 'check_count': len(checks), 'runtime_connected': False, 'channel_and_plugin_crud_readback': True, 'credentials_printed': False, 'temporary_records_removed': True, 'stock_emby_rule_update': stock_rule_update, 'emby_plugin_version': original['version'], 'invalid_ranges_rejected_without_jobs': bool(args.verify_range_guards)}
    (artifacts / 'http-report.json').write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
