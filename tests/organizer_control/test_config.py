"""管理配置的隔离回归测试；不读取仓库/生产配置。"""
import os
import tempfile
import unittest
from pathlib import Path

from organizer_control import ConfigStore
from organizer_control.errors import ConflictError, ValidationError


class ConfigStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'config.yaml'
        self.path.write_text('# keep this comment\napi_id: 12345\napi_hash: private-hash\n'
                             'web_port: 5000 # port comment\nunknown:\n  keep: original\n'
                             'proxy:\n  password: proxy-password\n  hostname: localhost\n'
                             'chat:\n- chat_id: -10012345\n  last_read_message_id: 10\n', encoding='utf-8')
        self.store = ConfigStore(self.path)

    def test_settings_mask_nested_and_exclude_chat(self):
        result = self.store.read_settings()
        self.assertNotIn('chat', result['settings'])
        self.assertEqual('********', result['settings']['api_hash'])
        self.assertEqual('********', result['settings']['proxy']['password'])
        self.assertIn('proxy.password', result['configured_secrets'])
        self.assertIn('web_port', result['restart_required_fields'])
        self.assertIn('schema', result)

    def test_patch_preserves_unknown_comments_and_secret(self):
        before = self.store.read_settings()
        result = self.store.update_settings({'api_hash': '', 'proxy': {'password': '********'},
                                             'unknown': {'new': 2}, 'web_port': 5001}, before['revision'])
        self.assertEqual({'web_port', 'unknown'}, set(result['restart_required']))
        raw = self.store.read()
        self.assertEqual('private-hash', raw['api_hash'])
        self.assertEqual('proxy-password', raw['proxy']['password'])
        self.assertEqual({'keep': 'original', 'new': 2}, raw['unknown'])
        self.assertIn('# keep this comment', self.path.read_text())
        self.assertIn('# port comment', self.path.read_text())

    def test_nested_list_secrets_preserved(self):
        self.store.update_settings({'remotes': [{'name': 'one', 'access_token': 'hidden', 'extra': 9}]})
        self.store.update_settings({'remotes': [{'name': 'one', 'access_token': '', 'visible': True}]})
        self.assertEqual('hidden', self.store.read()['remotes'][0]['access_token'])
        self.assertEqual(9, self.store.read()['remotes'][0]['extra'])
        self.assertEqual('********', self.store.read_settings()['settings']['remotes'][0]['access_token'])

    def test_api_id_normalizes_to_persisted_integer_without_mutating_patch(self):
        for value, expected in ((67890, 67890), ('12345', 12345), ('00067890', 67890)):
            with self.subTest(value=value):
                patch = {'api_id': value, 'api_hash': '', 'proxy': {'password': '********'}}
                result = self.store.update_settings(patch)
                self.assertEqual(value, patch['api_id'])
                raw = ConfigStore(self.path).read()
                self.assertIs(type(raw['api_id']), int)
                self.assertEqual(expected, raw['api_id'])
                self.assertIs(type(result['settings']['api_id']), int)
                self.assertEqual('private-hash', raw['api_hash'])
                self.assertEqual('proxy-password', raw['proxy']['password'])
                self.assertEqual('********', result['settings']['api_hash'])
                self.assertEqual('********', result['settings']['proxy']['password'])
                self.assertEqual('integer', result['schema']['api_id']['type'])

    def test_api_id_invalid_values_are_validation_errors_and_atomic(self):
        before = self.path.read_bytes()
        for value in (True, False, 123.0, 123.5, 0, -1, None, '', '********',
                      '123.5', '1e3', '²', '１２３', [], {}, 2**63, '9' * 5000):
            with self.subTest(value=str(value)[:40]):
                with self.assertRaises(ValidationError):
                    self.store.update_settings({'api_id': value, 'web_port': 5010})
                self.assertEqual(before, self.path.read_bytes())

    def test_omitted_api_id_and_hidden_secrets_are_not_replaced(self):
        self.store.update_settings({'api_hash': None, 'proxy': {'password': '[REDACTED]'},
                                    'unknown': {'new': 2}})
        raw = self.store.read()
        self.assertIs(type(raw['api_id']), int)
        self.assertEqual(12345, raw['api_id'])
        self.assertEqual('private-hash', raw['api_hash'])
        self.assertEqual('proxy-password', raw['proxy']['password'])

    def test_stale_revision_is_conflict(self):
        revision = self.store.read_settings()['revision']
        self.store.update_settings({'web_port': 5002})
        with self.assertRaises(ConflictError):
            self.store.update_settings({'web_port': 5003}, revision)
        self.assertEqual(5002, self.store.read()['web_port'])

    def test_invalid_patch_is_atomic(self):
        before = self.path.read_bytes()
        for patch in ({'web_port': 0}, {'max_download_task': False}, {'media_types': ['shell']},
                      {'proxy': {'port': 99999}}, {'chat': []}, {'debug_web': 'yes'}):
            with self.subTest(patch=patch):
                with self.assertRaises(ValidationError):
                    self.store.update_settings(patch)
                self.assertEqual(before, self.path.read_bytes())

    def test_channel_ids_persist_and_organizer_opt_in(self):
        channel = self.store.channels()[0]
        self.assertTrue(channel['id'])
        self.assertEqual('', channel['organizer'])
        self.assertFalse(channel['listen'])
        self.assertEqual(channel['id'], ConfigStore(self.path).channels()[0]['id'])

    def test_channel_link_normalization_and_patch(self):
        first = self.store.save_channel({'chat_id': 'https://t.me/c/98765/21', 'title': '测试',
                                         'listen': True, 'authors': ['#小智', '小智', '作者乙']})
        self.assertEqual(-10098765, first['chat_id'])
        self.assertEqual(['小智', '作者乙'], first['authors'])
        second = self.store.save_channel({'title': '改名'}, first['id'])
        self.assertEqual(first['id'], second['id'])
        self.assertEqual(-10098765, second['chat_id'])
        self.assertEqual('', second['organizer'])
        public = self.store.save_channel({'chat_id': 'https://t.me/example_channel/11'})
        self.assertEqual('@example_channel', public['chat_id'])

    def test_channel_rating_round_trip_whitelist_and_default_for_legacy(self):
        channel = self.store.channels()[0]
        self.assertEqual('', channel['rating'])
        saved = self.store.save_channel({'organizer': 'emby', 'rating': 'PG-13'}, channel['id'])
        self.assertEqual('PG-13', saved['rating'])
        self.assertEqual('PG-13', ConfigStore(self.path).channels()[0]['rating'])
        reset = self.store.save_channel({'organizer': ''}, channel['id'])
        self.assertEqual('', reset['rating'])
        self.assertEqual('', self.store.read()['chat'][0]['rating'])
        self.store.save_channel({'organizer': 'emby', 'rating': 'TV-MA'}, channel['id'])
        self.assertEqual('TV-MA', self.store.channels()[0]['rating'])
        for value in ('PG-14', 'not-rated', 13, None, 'G' * 30):
            with self.subTest(value=value):
                with self.assertRaises(ValidationError):
                    self.store.save_channel({'rating': value}, channel['id'])

    def test_channel_validation_and_duplicate(self):
        for patch in ({'chat_id': 0}, {'chat_id': '../../etc/passwd'}, {'chat_id': '@another', 'listen': 1},
                      {'chat_id': '@another', 'authors': 'x'}, {'chat_id': '@another', 'output_dir': '../bad'},
                      {'chat_id': '@another', 'download_filter': '__import__("os")'},
                      {'chat_id': '@another', 'media_types': ['unknown']}):
            with self.subTest(patch=patch):
                with self.assertRaises(ValidationError):
                    self.store.save_channel(patch)
        with self.assertRaises(ConflictError):
            self.store.save_channel({'chat_id': '-10012345'})

    def test_filter_legacy_language_is_validated_without_execution(self):
        channel = self.store.save_channel({'chat_id': '@another',
            'download_filter': "message_date >= 2022-12-01 00:00:00 and file_size < 500MB and caption != r'ad'"})
        self.assertIn('500MB', channel['download_filter'])
        with self.assertRaises(ValidationError):
            self.store.save_channel({'download_filter': 'file_size >'}, channel['id'])

    def test_disabled_legacy_and_delete(self):
        channel = self.store.save_channel({'chat_id': '@another', 'disabled': True})
        self.assertFalse(channel['enabled'])
        self.store.delete_channel(channel['id'])
        self.assertEqual(1, len(self.store.channels()))

    def test_runtime_merge_does_not_overwrite_web_changes_or_resurrect(self):
        baseline = self.store.read()
        channel = self.store.channels()[0]
        baseline = self.store.read()
        self.store.update_settings({'web_port': 5010, 'unknown': {'keep': 'web'}})
        self.store.save_channel({'title': 'web title', 'authors': ['新作者']}, channel['id'])
        stale = dict(baseline)
        stale['web_port'] = 5000
        stale['chat'][0]['last_read_message_id'] = 55
        stale['chat'][0]['title'] = 'stale title'
        self.store.merge_runtime(stale)
        current = self.store.read()
        self.assertEqual(5010, current['web_port'])
        self.assertEqual('web', current['unknown']['keep'])
        self.assertEqual(55, current['chat'][0]['last_read_message_id'])
        self.assertEqual('web title', current['chat'][0]['title'])
        self.store.delete_channel(channel['id'])
        self.store.merge_runtime(stale)
        self.assertEqual([], self.store.channels())

    def test_legacy_single_chat_migrates_without_losing_cursor(self):
        self.path.write_text('chat_id: -10055\nlast_read_message_id: 42\nids_to_retry: [7]\n')
        channel = ConfigStore(self.path).channels()[0]
        self.assertEqual(-10055, channel['chat_id'])
        self.assertEqual(42, channel['last_read_message_id'])
        self.assertEqual([7], channel['ids_to_retry'])

    def test_config_write_private_and_reject_non_mapping(self):
        self.store.update_settings({'new_field': {'x': 3}})
        self.assertEqual(0, os.stat(self.path).st_mode & 0o077)
        with self.assertRaises(ValidationError):
            self.store.update_settings(['not a mapping'])

    def test_channel_runtime_cursor_does_not_rewind(self):
        channel = self.store.channels()[0]
        self.store.merge_runtime({'chat': [{'id': channel['id'], 'last_read_message_id': 20}]})
        self.store.merge_runtime({'chat': [{'id': channel['id'], 'last_read_message_id': 12}]})
        self.assertEqual(20, self.store.channels()[0]['last_read_message_id'])


    def test_parallel_patches_preserve_all_unknown_fields(self):
        from concurrent.futures import ThreadPoolExecutor
        def save(index):
            ConfigStore(self.path).update_settings({'unknown': {'parallel_' + str(index): index}})
        with ThreadPoolExecutor(max_workers=6) as pool:
            list(pool.map(save, range(12)))
        result = self.store.read()['unknown']
        self.assertEqual('original', result['keep'])
        for index in range(12):
            self.assertEqual(index, result['parallel_' + str(index)])

    def test_invalid_legacy_flags_fail_closed_without_rewriting_values(self):
        self.path.write_text('chat:\n- chat_id: -10012345\n  enabled: "yes"\n  listen: true\n  authors: invalid-string\n')
        channel = self.store.channels()[0]
        self.assertFalse(channel['enabled'])
        self.assertFalse(channel['listen'])
        self.assertTrue(channel['validation_errors'])
        self.assertEqual('yes', self.store.read()['chat'][0]['enabled'])
        self.assertEqual('invalid-string', self.store.read()['chat'][0]['authors'])

    def test_nested_common_settings_validation(self):
        for patch in ({'proxy': {'password': []}}, {'proxy': {'hostname': False}},
                      {'upload_drive': {'enable_upload_file': 'yes'}}, {'file_name_prefix': ['shell']},
                      {'allowed_user_ids': [False]}, {'filter_advertisement_list': 'wrong'}):
            with self.subTest(patch=patch):
                with self.assertRaises(ValidationError):
                    self.store.update_settings(patch)


if __name__ == '__main__':
    unittest.main()
