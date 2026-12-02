"""Secret-context regressions using generated data and real loopback HTTP."""
import http.client
import json
import secrets
import sqlite3
import tempfile
import threading
import unittest
from collections import UserDict
from http.cookies import SimpleCookie
from pathlib import Path

from werkzeug.serving import WSGIRequestHandler, make_server

from module.organizer_web import create_app
from organizer_control import ConfigStore, JobStore
from organizer_control.persistence import MASK, sanitize, secret_values
from organizer_control.service import ManagementService


class SecretValuesTests(unittest.TestCase):
    def setUp(self):
        self.values = [secrets.token_hex(18) for _ in range(4)]

    def check_values(self, value, expected):
        # Boolean assertions deliberately keep generated secrets out of failures.
        self.assertTrue(secret_values(value) == expected,
                        'secret leaves differ; values intentionally omitted')

    def test_secret_scalar_lists(self):
        self.check_values({'tokens': self.values}, self.values)

    def test_secret_list_of_maps(self):
        self.check_values({'credentials': [{'value': self.values[0]},
                                          {'name': self.values[1]}]}, self.values[:2])

    def test_secret_multilevel_mapping(self):
        self.check_values(UserDict({'credentials': UserDict({'outer': {
            'inner': {'value': self.values[0]}}})}), self.values[:1])

    def test_secret_nested_lists_and_mixed_containers(self):
        self.check_values({'tokens': [[self.values[0]], {'items': [
            {'value': self.values[1]}, [self.values[2]]]}]}, self.values[:3])

    def test_secret_integer_leaves(self):
        number = secrets.randbelow(10**15) + 10**15
        self.check_values({'api_key': number, 'credentials': {
            'value': -number, 'items': [number]}},
            [str(number), str(-number), str(number)])

    def test_ignores_blank_and_boolean_secret_leaves(self):
        self.check_values({'password': '', 'api_key': None, 'session': True,
                           'secret': False, 'tokens': ['', None, True, False, {}, [],
                               {'value': '', 'enabled': True, 'other': False,
                                'missing': None}]}, [])

    def test_preserves_independent_secret_key_semantics(self):
        self.check_values({'ordinary': {'api_hash': self.values[0], 'items': [
            {'key': self.values[1]}, {'session': self.values[2]}]},
            'AUTHORIZATION': self.values[3]}, self.values)

    def test_does_not_collect_or_mask_ordinary_leaves(self):
        value = {'ordinary': {'value': self.values[0], 'count': 23456,
                             'items': [self.values[1], {'name': self.values[2]}]}}
        self.check_values(value, [])
        message = ' | '.join(self.values[:3]) + ' | 23456'
        self.assertTrue(sanitize(message, secret_values(value)) == message,
                        'ordinary leaves were over-redacted')

    def test_secret_context_does_not_escape_to_siblings(self):
        value = {'credentials': {'value': self.values[0]},
                 'ordinary': {'value': self.values[1], 'password': self.values[2]},
                 'items': [self.values[3]]}
        self.check_values(value, [self.values[0], self.values[2]])
        message = ' | '.join(self.values)
        expected = ' | '.join([MASK, self.values[1], MASK, self.values[3]])
        self.assertTrue(sanitize(message, secret_values(value)) == expected,
                        'secret context escaped its container')

    def test_root_scalars_and_unmarked_lists_are_not_secret(self):
        for value in (self.values[0], 23456, True, None, self.values):
            self.check_values(value, [])


class QuietRequestHandler(WSGIRequestHandler):
    def log(self, *args, **kwargs):
        pass


class SecretRedactionHTTPTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='organizer-redaction-')
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.leaves = [secrets.token_hex(18) for _ in range(4)]
        number = secrets.randbelow(10**15) + 10**15
        self.leaves.append(str(number))
        self.password = secrets.token_urlsafe(32)
        self.public = 'visible-marker 23456 True False'
        document = {'web_login_secret': self.password,
                    'credentials': {'value': self.leaves[0], 'nested': {
                        'items': [{'alias': self.leaves[1]}, {'value': number}]}},
                    'tokens': [self.leaves[2], {'value': self.leaves[3]}],
                    'public': {'value': self.public, 'count': 23456,
                               'enabled': True, 'disabled': False}}
        config_path = self.root / 'config.yaml'
        config_path.write_text(json.dumps(document), encoding='utf-8')
        self.config = ConfigStore(config_path)
        self.jobs = JobStore(self.root / 'jobs.sqlite3')
        service = ManagementService(self.config, jobs=self.jobs, state_dir=self.root)
        app = create_app(service)
        self.server = make_server('127.0.0.1', 0, app,
                                  request_handler=QuietRequestHandler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.thread.join, 5)
        self.addCleanup(self.server.shutdown)
        self.thread.start()
        self.cookie = ''
        status, _, _ = self.request('GET', '/events')
        self.assertEqual(401, status)
        status, auth, _ = self.request('GET', '/status')
        self.assertEqual(200, status)
        status, auth, _ = self.request('POST', '/auth/login',
                                       {'password': self.password}, auth['csrf_token'])
        self.assertEqual(200, status)
        self.assertTrue(auth['authenticated'])
        status, settings, text = self.request('GET', '/settings')
        self.assertEqual(200, status)
        self.assert_absent(text)
        self.assertEqual(MASK, settings['settings']['credentials'])
        self.assertEqual(MASK, settings['settings']['tokens'])
        self.assertEqual(self.public, settings['settings']['public']['value'])
        self.message = 'redaction-probe | ' + ' | '.join(self.leaves + [self.public])
        self.masked = 'redaction-probe | ' + ' | '.join(
            [MASK] * len(self.leaves) + [self.public])

    def request(self, method, route, payload=None, csrf=None):
        connection = http.client.HTTPConnection('127.0.0.1', self.server.server_port,
                                                timeout=5)
        headers = {'Cookie': self.cookie}
        if csrf is not None:
            headers['X-CSRF-Token'] = csrf
        if payload is not None:
            headers['Content-Type'] = 'application/json'
        try:
            connection.request(method, '/api/organizer' + route,
                               body=json.dumps(payload) if payload is not None else None,
                               headers=headers)
            response = connection.getresponse()
            cookie = SimpleCookie()
            cookie.load(response.getheader('Set-Cookie', ''))
            if cookie:
                self.cookie = '; '.join(k + '=' + v.value for k, v in cookie.items())
            text = response.read().decode('utf-8')
            return response.status, json.loads(text), text
        finally:
            connection.close()

    def assert_absent(self, text):
        self.assertTrue(all(value not in text for value in self.leaves + [self.password]),
                        'generated secret leaked; values intentionally omitted')

    def check_events(self, job_id):
        status, payload, text = self.request('GET', '/events')
        self.assertEqual(200, status)
        self.assert_absent(text)
        self.assertEqual(payload['total'], len(payload['events']))
        matching = [event for event in payload['events']
                    if event['job_id'] == job_id and 'redaction-probe' in event['message']]
        self.assertEqual(1, len(matching))
        self.assertIn(self.masked, matching[0]['message'])
        self.assertTrue(set(self.config.secret_values()) ==
                        set(self.leaves + [self.password]),
                        'ConfigStore did not collect precisely the configured secrets')
        with sqlite3.connect(self.jobs.path) as connection:
            stored = connection.execute('SELECT message FROM events WHERE job_id=?',
                                        (job_id,)).fetchall()
        self.assert_absent(json.dumps(stored))
        return matching[0]

    def test_log_secrets_are_durably_masked_in_authenticated_http_events(self):
        job = self.jobs.enqueue('organize')
        self.jobs.log('error', self.message, job['id'])
        event = self.check_events(job['id'])
        self.assertEqual(self.masked, event['message'])

    def test_update_error_and_steps_are_masked_in_authenticated_http_events(self):
        job = self.jobs.enqueue('organize')
        self.jobs.update(job['id'], status='failed', step='redaction_check',
                         error=self.message)
        self.check_events(job['id'])
        reopened = JobStore(self.jobs.path, recover=False).get(job['id'])
        self.assert_absent(json.dumps(reopened))
        self.assertEqual(self.masked, reopened['error'])
        self.assertEqual(self.masked, reopened['steps'][-1]['error'])
        self.assertEqual('redaction_check', reopened['steps'][-1]['step'])
        status, payload, text = self.request('GET', '/jobs/' + job['id'])
        self.assertEqual(200, status)
        self.assert_absent(text)
        self.assertEqual(self.masked, payload['job']['error'])
        self.assertEqual(self.masked, payload['job']['steps'][-1]['error'])


if __name__ == '__main__':
    unittest.main()
