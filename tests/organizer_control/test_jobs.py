"""SQLite 队列、恢复、游标和事件的真实持久化测试。"""
import tempfile
import unittest
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor

from organizer_control import JobStore
from organizer_control.errors import ConflictError, NotFoundError, ValidationError


class JobStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'jobs.sqlite3'
        self.jobs = JobStore(self.path)

    def test_enqueue_and_reopen(self):
        job = self.jobs.enqueue('backfill', 'channel', {'limit': 10}, snapshot={'authors': ['作者']})
        reopened = JobStore(self.path).get(job['id'])
        self.assertEqual('queued', reopened['status'])
        self.assertEqual({'authors': ['作者']}, reopened['snapshot'])
        self.assertEqual({'limit': 10}, reopened['payload'])
        self.assertEqual(1, self.jobs.list()['total'])

    def test_source_rule_version_dedupe(self):
        source = {'chat_id': -10012, 'message_id': 11, 'media_group_id': 'album'}
        first = self.jobs.enqueue('organize', source=source, plugin_id='emby', plugin_version=1,
                                  snapshot={'authors': ['甲']})
        same = self.jobs.enqueue('organize', source={**source, 'message_id': 12}, plugin_id='emby',
                                 plugin_version=1, snapshot={'authors': ['甲']})
        self.assertEqual(first['id'], same['id'])
        changed = self.jobs.enqueue('organize', source=source, plugin_id='emby', plugin_version=2,
                                    snapshot={'authors': ['甲']})
        self.assertNotEqual(first['id'], changed['id'])
        changed_rule = self.jobs.enqueue('organize', source=source, plugin_id='emby', plugin_version=1,
                                         snapshot={'authors': ['乙']})
        self.assertNotEqual(first['id'], changed_rule['id'])

    def test_progress_failure_steps_retry(self):
        job = self.jobs.enqueue('organize')
        self.jobs.update(job['id'], status='downloading', step='video', progress=30)
        self.jobs.update(job['id'], status='failed', error='network failure', step='download_failed')
        failed = self.jobs.get(job['id'])
        self.assertEqual('network failure', failed['error'])
        self.assertEqual(30, failed['progress'])
        self.assertGreaterEqual(len(failed['steps']), 3)
        retried = self.jobs.retry(job['id'])
        self.assertEqual('queued', retried['status'])
        self.assertEqual(1, retried['attempts'])
        self.assertEqual(0, retried['progress'])
        self.assertIsNone(retried['error'])
        self.assertTrue(self.jobs.events()['events'])

    def test_recovery_never_leaves_active_claim(self):
        job = self.jobs.enqueue('organize')
        self.jobs.update(job['id'], status='running', step='parse')
        recovered = JobStore(self.path)
        self.assertEqual('interrupted', recovered.get(job['id'])['status'])
        self.assertEqual(0, recovered.stats()['active'])
        self.assertIn('中断', recovered.get(job['id'])['error'])

    def test_claim_is_atomic(self):
        job = self.jobs.enqueue('organize')
        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(lambda _: self.jobs.claim(), range(6)))
        claimed = [r for r in results if r is not None]
        self.assertEqual(1, len(claimed))
        self.assertEqual(job['id'], claimed[0]['id'])

    def test_list_total_pagination_and_filter(self):
        for index in range(7):
            self.jobs.enqueue('backfill', {'index': index})
        result = self.jobs.list(status='queued', limit=2, offset=3)
        self.assertEqual(7, result['total'])
        self.assertEqual(2, len(result['jobs']))
        self.assertEqual(7, self.jobs.stats()['queued'])

    def test_invalid_update_does_not_write(self):
        job = self.jobs.enqueue('organize')
        for change in ({'status': 'invented'}, {'progress': 101}, {'progress': -1}, {'id': 'evil'}):
            with self.subTest(change=change):
                with self.assertRaises(ValidationError):
                    self.jobs.update(job['id'], **change)
        self.assertEqual('queued', self.jobs.get(job['id'])['status'])
        with self.assertRaises(NotFoundError):
            self.jobs.get('missing')

    def test_retry_only_failed_or_interrupted(self):
        job = self.jobs.enqueue('organize')
        with self.assertRaises(ConflictError):
            self.jobs.retry(job['id'])
        self.jobs.update(job['id'], status='completed', result={'items': []})
        with self.assertRaises(ConflictError):
            self.jobs.retry(job['id'])

    def test_cursors_persist_monotonic(self):
        self.assertEqual(0, self.jobs.get_cursor('channel'))
        self.jobs.set_cursor('channel', 13)
        self.jobs.set_cursor('channel', 5)
        self.assertEqual(13, JobStore(self.path).get_cursor('channel'))
        with self.assertRaises(ValidationError):
            self.jobs.set_cursor('channel', -1)

    def test_jobs_and_cursor_transaction(self):
        self.jobs.persist_jobs_and_cursor('channel', [{'kind': 'organize', 'payload': {'x': 1}}], 20)
        self.assertEqual(20, self.jobs.get_cursor('channel'))
        self.assertEqual(1, self.jobs.list()['total'])
        with self.assertRaises(ValidationError):
            self.jobs.persist_jobs_and_cursor('channel', [{'kind': 'organize'}, {'kind': ''}], 30)
        self.assertEqual(20, self.jobs.get_cursor('channel'))
        self.assertEqual(1, self.jobs.list()['total'])

    def test_sanitized_events_and_durable_state(self):
        self.jobs.log('password=private-value api_hash: 1234567890abcdef1234567890abcdef')
        event = self.jobs.events()['events'][0]
        self.assertNotIn('private-value', event['message'])
        self.assertNotIn('1234567890abcdef', event['message'])
        self.jobs.set_state('download_state', 'pause')
        self.assertEqual('pause', JobStore(self.path).get_state('download_state'))


    def test_quoted_credentials_and_invalid_json_payload(self):
        self.jobs.log('warning', 'password="two word value"; token=second-value; url=https://user:third-value@example.invalid')
        message = self.jobs.events()['events'][0]['message']
        for value in ('two word value', 'second-value', 'third-value'):
            self.assertNotIn(value, message)
        with self.assertRaises(ValidationError):
            self.jobs.enqueue('organize', payload={'invalid': float('nan')})
        self.assertEqual(0, self.jobs.list()['total'])


if __name__ == '__main__':
    unittest.main()
