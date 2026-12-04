"""Latest-rule execution with real worker, archive IO and durable job readback."""
import asyncio
import hashlib
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from organizer import OrganizerEngine
from organizer._filesystem import SecureFS
from organizer_control import ConfigStore, JobStore
from organizer_control.errors import ConflictError, UnavailableError
from organizer_control.runtime import OrganizerRuntimeService, TelegramRuntime
from organizer_control.service import ManagementService
from plugins.emby import provider


RULE = '''
def parse(message, options):
    return {"metadata": {"title": "Fixture", "author": "Allowed", "plot": "Safe plot"}}

def plan(message, parsed, options):
    items = []
    for key in KEYS:
        items.append({"key": key, "directory": "Library/" + key,
                      "title": "Work " + key,
                      "files": [{"path": key + ".mp4", "media_id": key, "role": "video"},
                                {"path": NFO, "role": "nfo", "text": '<movie><title>RULE_TITLE</title><customrating>' + options.get("rating", "PG") + '</customrating></movie>'}]})
    return {"items": items}
'''


def rule(nfo='"movie.nfo"', keys='["11", "12"]', title='old'):
    return RULE.replace('KEYS', keys).replace('NFO', nfo).replace('RULE_TITLE', title)


@pytest.fixture
def library(tmp_path):
    engine = OrganizerEngine(tmp_path / 'state')
    saved = engine.plugins.create('latest-fixture', 'Synthetic', 'latest_fixture.py', rule(), package_id='emby')
    output = tmp_path / 'library'
    message = {'chat_id': -10012345, 'message_id': 11, 'media_group_id': 'fixture-album',
               'chat_title': 'Synthetic source', 'caption': 'Synthetic caption',
               'media': [{'id': key, 'type': 'video', 'size': 7} for key in ('11', '12')]}
    paths = {}
    for key in ('11', '12'):
        path = tmp_path / (key + '.mp4')
        path.write_bytes(b'fixture')
        paths[key] = str(path)
    result = engine.organize('latest-fixture', message, paths, output,
                             {'plugin_version': saved['version'], 'rating': 'PG'})
    config = ConfigStore(tmp_path / 'config.yaml')
    channel = config.save_channel({'chat_id': message['chat_id'], 'organizer': 'latest-fixture',
                                   'output_dir': str(output), 'authors': ['Allowed'],
                                   'plugin_options': {'rating': 'PG'}})
    jobs = JobStore(tmp_path / 'jobs.sqlite3', recover=False)
    job = jobs.enqueue('telegram_message', channel['id'],
                       {'message': message, 'stage': 'metadata_refresh', 'media_message_ids': [11, 12]},
                       source={'chat_id': message['chat_id'], 'message_id': 11,
                               'media_group_id': message['media_group_id']},
                       snapshot=dict(channel, plugin_options={'rating': 'PG'}),
                       plugin_id='latest-fixture', plugin_version=saved['version'])
    job = jobs.update(job['id'], status='completed', result=result)
    service = ManagementService(config, engine, jobs, state_dir=tmp_path / 'control')
    calls = []
    value = {'chat_id': message['chat_id'], 'message_id': 11, 'chat_title': 'Synthetic source',
             'reaction_counts': [{'emoji': '👍', 'count': 16}],
             'reaction_counts_checked_at': '2026-12-04T06:00:00+00:00'}
    def fetch(job_id, index):
        calls.append((job_id, index))
        return value
    service.runtime = SimpleNamespace(refresh_archive_reactions=fetch)
    return SimpleNamespace(engine=engine, output=output, message=message, paths=paths,
                           config=config, channel=channel, jobs=jobs, job=job, service=service,
                           saved=saved, value=value, calls=calls)


def update(lib, code=None):
    current = lib.engine.plugins.get('latest-fixture')
    return lib.engine.plugins.update('latest-fixture', code or rule('key + ".nfo"', title='new'),
                                     expected_version=current['version'])


def items(lib):
    return lib.jobs.get(lib.job['id'])['result']['items']


def test_save_does_not_rewrite_archives(library):
    lib = library
    before = (lib.output / '.organizer/index.json').read_bytes()
    update(lib)
    assert lib.service.archives()['total'] == 2
    assert (lib.output / '.organizer/index.json').read_bytes() == before
    assert lib.jobs.get(lib.job['id'])['plugin_version'] == lib.saved['version']


def test_refresh_replans_latest_nfo_preserves_scanner_fields_and_media(library):
    lib = library
    original = items(lib)[0]
    video = Path(original['video'])
    inode = video.stat().st_ino
    target = video.with_suffix('.nfo')
    scanner = b'<fileinfo><streamdetails><video><codec>h264</codec></video></streamdetails></fileinfo><lockdata>true</lockdata><scanner-extra a="x">keep &amp; exact</scanner-extra>'
    target.write_bytes(b'<movie><title>scanner title</title>' + scanner + b'</movie>')
    archive_id = next(x['archive_id'] for x in lib.service.archives()['archives'] if x['index'] == 0)
    latest = update(lib)
    for path in lib.paths.values():
        Path(path).unlink()
    response = lib.service.archive_action(archive_id, 'refresh_reactions', {})
    assert response['nfo_rating'] == '1.6'
    assert response['archive']['archive_id'] == archive_id
    assert response['archive']['plugin_version'] == latest['version']
    assert scanner in target.read_bytes()
    assert b'<title>new</title>' in target.read_bytes()
    assert b'<rating>1.6</rating>' in target.read_bytes()
    assert not (target.parent / 'movie.nfo').exists()
    assert video.stat().st_ino == inode and video.read_bytes() == b'fixture'
    saved = lib.jobs.get(lib.job['id'])
    assert saved['plugin_version'] == saved['result']['plugin_version'] == latest['version']
    record = json.loads((lib.output / '.organizer/index.json').read_text())['archives'].popitem()[1]
    nfo = next(f for f in record['items'][0]['files'] if f['role'] == 'nfo')
    assert nfo['path'] == str(target)
    assert nfo['sha256'] == hashlib.sha256(target.read_bytes()).hexdigest()


def test_batch_reordered_plan_keeps_offsets_and_rates_each_work(library):
    lib = library
    before = {x['archive_id']: x['index'] for x in lib.service.archives()['archives']}
    update(lib, rule('key + ".nfo"', keys='["12", "11"]', title='new'))
    cache = {}
    for entry in lib.service.archives()['archives']:
        provider.archive_batch_item(lib.service, entry, 'refresh_reactions', cache)
    assert len(lib.calls) == 1
    after = lib.service.archives()['archives']
    assert {x['archive_id']: x['index'] for x in after} == before
    assert [item['key'] for item in items(lib)] == ['11', '12']
    for item in items(lib):
        assert Path(item['nfo']).name == item['key'] + '.nfo'
        assert b'<rating>1.6</rating>' in Path(item['nfo']).read_bytes()


def test_refresh_freezes_version_before_telegram_fetch(library):
    lib = library
    selected = update(lib)
    def fetch(*args):
        update(lib, rule('"even-newer.nfo"', title='too-new'))
        return lib.value
    lib.service.runtime.refresh_archive_reactions = fetch
    lib.service.refresh_archive_reactions(lib.job['id'], 0)
    assert lib.jobs.get(lib.job['id'])['plugin_version'] == selected['version']
    assert Path(items(lib)[0]['nfo']).name == '11.nfo'


def test_new_rule_rejection_never_falls_back_or_writes_old_nfo(library):
    lib = library
    old = Path(items(lib)[0]['nfo']).read_bytes()
    update(lib, 'def match(message, options):\n    return {"status": "rejected", "reason": "new rule rejects"}\n' + rule())
    with pytest.raises((UnavailableError, ConflictError)):
        lib.service.refresh_archive_reactions(lib.job['id'], 0)
    assert Path(items(lib)[0]['nfo']).read_bytes() == old
    assert 'reaction_counts' not in lib.jobs.get(lib.job['id'])['result']['source']


def test_missing_archived_required_media_fails_without_downloading(library):
    lib = library
    update(lib)
    Path(items(lib)[1]['video']).unlink()
    with pytest.raises((UnavailableError, ConflictError)):
        lib.service.refresh_archive_reactions(lib.job['id'], 0)
    assert Path(items(lib)[0]['nfo']).name == 'movie.nfo'
    runtime = TelegramRuntime(OrganizerRuntimeService(lib.config, lib.jobs, lib.engine), SimpleNamespace(is_connected=True),
                              legacy_download=lambda *a: pytest.fail('missing archived bytes must fail, not redownload'))
    lib.jobs.update(lib.job['id'], status='failed', payload=dict(lib.job['payload'], stage='downloading'))
    lib.jobs.retry(lib.job['id'])
    asyncio.run(runtime.process_pending_once())
    assert lib.jobs.get(lib.job['id'])['status'] == 'failed'


def test_latest_plan_cannot_silently_delete_a_sibling(library):
    lib = library
    update(lib, rule('key + ".nfo"', keys='["11"]'))
    with pytest.raises((UnavailableError, ConflictError)):
        lib.service.refresh_archive_reactions(lib.job['id'], 0)
    assert lib.service.archives()['total'] == 2
    assert all(Path(item['directory']).is_dir() for item in items(lib))


def test_deleted_sibling_not_revived_and_item_offsets_stay_stable(library):
    lib = library
    first = next(x for x in lib.service.archives()['archives'] if x['index'] == 0)
    lib.service.delete_archive_item(first['archive_id'], {'delete_files': True, 'expected_revision': first['deletion_revision']})
    update(lib, rule('key + ".nfo"', keys='["12", "11"]'))
    lib.service.refresh_archive_reactions(lib.job['id'], 1)
    assert lib.service.archives()['total'] == 1
    assert items(lib)[0]['archive_deleted']
    assert items(lib)[1]['key'] == '12'
    assert not Path(items(lib)[0]['directory']).exists()
    update(lib, rule('key + ".nfo"', keys='["11"]'))
    before = Path(items(lib)[1]['nfo']).read_bytes()
    with pytest.raises((UnavailableError, ConflictError)):
        lib.service.refresh_archive_reactions(lib.job['id'], 1)
    assert Path(items(lib)[1]['nfo']).read_bytes() == before


def test_scanner_target_symlink_fails_closed(library, tmp_path):
    lib = library
    original = items(lib)[0]
    outside = tmp_path / 'outside.nfo'
    outside.write_bytes(b'<movie><lockdata>true</lockdata></movie>')
    Path(original['video']).with_suffix('.nfo').symlink_to(outside)
    update(lib)
    with pytest.raises((UnavailableError, ConflictError)):
        lib.service.refresh_archive_reactions(lib.job['id'], 0)
    assert outside.read_bytes() == b'<movie><lockdata>true</lockdata></movie>'
    assert lib.jobs.get(lib.job['id'])['plugin_version'] == lib.saved['version']


def test_public_list_resynchronizes_after_index_commit_sqlite_failure(library, monkeypatch):
    lib = library
    before = {x['archive_id']: x['index'] for x in lib.service.archives()['archives']}
    latest = update(lib)
    with monkeypatch.context() as patch:
        patch.setattr(lib.jobs, 'sync_archive_result', lambda *a, **kw: (_ for _ in ()).throw(OSError('synthetic SQLite failure')))
        with pytest.raises((UnavailableError, ConflictError)):
            lib.service.refresh_archive_reactions(lib.job['id'], 0)
    reloaded = ManagementService(lib.config, lib.engine, JobStore(lib.jobs.path, recover=False), state_dir=lib.service.state_dir)
    listing = reloaded.archives()
    assert {x['archive_id']: x['index'] for x in listing['archives']} == before
    assert all(x['plugin_version'] == latest['version'] for x in listing['archives'])
    lib.service.refresh_archive_reactions(lib.job['id'], 0)
    assert b'<rating>1.6</rating>' in Path(items(lib)[0]['nfo']).read_bytes()


def test_retry_uses_latest_and_archived_media_without_download(library):
    lib = library
    latest = update(lib)
    runtime = TelegramRuntime(OrganizerRuntimeService(lib.config, lib.jobs, lib.engine), SimpleNamespace(is_connected=True),
                              legacy_download=lambda *a: pytest.fail('must reuse archive'))
    payload = dict(lib.job['payload'], stage='downloading')
    lib.jobs.update(lib.job['id'], status='failed', payload=payload)
    lib.jobs.retry(lib.job['id'])
    for path in lib.paths.values():
        Path(path).unlink()
    asyncio.run(runtime.process_pending_once())
    saved = lib.jobs.get(lib.job['id'])
    assert saved['status'] == 'completed', saved.get('error')
    assert saved['plugin_version'] == saved['result']['plugin_version'] == latest['version']
    assert Path(saved['result']['items'][0]['nfo']).name == '11.nfo'


def test_retry_keeps_one_version_and_frozen_options_during_saves(library):
    lib = library
    selected = update(lib)
    lib.config.save_channel({'plugin_options': {'rating': 'TV-MA'}}, lib.channel['id'])
    runtime = TelegramRuntime(OrganizerRuntimeService(lib.config, lib.jobs, lib.engine), SimpleNamespace(is_connected=True),
                              legacy_download=lambda *a: pytest.fail('must reuse archive'))
    original = runtime._assert_job_policy
    saved_during_operation = []
    async def policy(*args):
        await original(*args)
        if not saved_during_operation:
            saved_during_operation.append(update(lib, rule('"later.nfo"', title='later')))
    runtime._assert_job_policy = policy
    lib.jobs.update(lib.job['id'], status='failed')
    lib.jobs.retry(lib.job['id'])
    asyncio.run(runtime.process_pending_once())
    saved = lib.jobs.get(lib.job['id'])
    assert saved['status'] == 'completed', saved['error']
    assert saved['plugin_version'] == selected['version']
    content = Path(saved['result']['items'][0]['nfo']).read_bytes()
    assert b'<title>new</title>' in content
    assert b'<customrating>PG</customrating>' in content


@pytest.mark.parametrize('boundary', ['first_old_rename', 'index_commit'])
def test_public_read_recovers_real_process_exit_during_replan(library, boundary):
    lib = library
    before = {x['archive_id']: x['index'] for x in lib.service.archives()['archives']}
    latest = update(lib)
    child = os.fork()
    if child == 0:
        if boundary == 'first_old_rename':
            original = SecureFS.rename
            def rename(fs, old, new):
                original(fs, old, new)
                if old == 'Library/11':
                    os._exit(91)
            SecureFS.rename = rename
        else:
            original = SecureFS.write_json
            def write_json(fs, path, value):
                original(fs, path, value)
                if path == '.organizer/index.json':
                    os._exit(91)
            SecureFS.write_json = write_json
        try:
            lib.service.refresh_archive_reactions(lib.job['id'], 0)
        finally:
            os._exit(92)
    _child, status = os.waitpid(child, 0)
    assert os.waitstatus_to_exitcode(status) == 91
    reloaded = ManagementService(lib.config, lib.engine, JobStore(lib.jobs.path, recover=False), state_dir=lib.service.state_dir)
    listing = reloaded.archives()
    assert {x['archive_id']: x['index'] for x in listing['archives']} == before
    expected = latest['version'] if boundary == 'index_commit' else lib.saved['version']
    assert all(x['plugin_version'] == expected for x in listing['archives'])
    assert not list((lib.output / '.organizer/transactions').iterdir())
    assert not list((lib.output / '.organizer/staging').iterdir())
    lib.service.refresh_archive_reactions(lib.job['id'], 0)
    assert b'<rating>1.6</rating>' in Path(items(lib)[0]['nfo']).read_bytes()


def test_retry_latest_rejection_skips_before_download(library):
    lib = library
    update(lib, 'def match(message, options):\n    return {"status": "rejected", "reason": "latest rejects"}\n' + rule())
    runtime = TelegramRuntime(OrganizerRuntimeService(lib.config, lib.jobs, lib.engine), SimpleNamespace(is_connected=True),
                              legacy_download=lambda *a: pytest.fail('rejected rule downloaded media'))
    lib.jobs.update(lib.job['id'], status='failed')
    lib.jobs.retry(lib.job['id'])
    asyncio.run(runtime.process_pending_once())
    assert lib.jobs.get(lib.job['id'])['status'] == 'skipped'
    assert (lib.output / 'Library/11/movie.nfo').exists()


def test_backfill_resolves_latest_before_fetch_and_keeps_it_for_scan(library):
    lib = library
    rejected = update(lib, 'def match(message, options):\n    return {"status": "rejected", "reason": "old rejects"}\n' + rule())
    runtime = TelegramRuntime(OrganizerRuntimeService(lib.config, lib.jobs, lib.engine), SimpleNamespace(is_connected=True))
    job = asyncio.run(runtime.enqueue_backfill(lib.channel['id'], {'start_id': 11, 'end_id': 12}))
    assert job['plugin_version'] == rejected['version']
    selected = update(lib)
    messages = [SimpleNamespace(id=int(key), chat=SimpleNamespace(id=lib.message['chat_id'], title='Synthetic source'),
                               chat_id=lib.message['chat_id'], media_group_id='fixture-album', caption='Synthetic caption',
                               video=SimpleNamespace(file_size=7, file_name=key + '.mp4', mime_type='video/mp4'), date=None)
                for key in ('11', '12')]
    fetched = []
    async def get_messages(chat_id, message_ids):
        if not fetched:
            fetched.append(update(lib, rule('"later.nfo"', title='later')))
        return messages
    async def get_media_group(chat_id, message_id):
        return messages
    runtime.client.get_messages = get_messages
    runtime.client.get_media_group = get_media_group
    asyncio.run(runtime.process_pending_once())
    assert lib.jobs.get(job['id'])['status'] == 'completed'
    child = next(row for row in lib.jobs.list()['jobs'] if row['id'] not in (lib.job['id'], job['id']))
    assert child['status'] == 'queued'
    assert child['plugin_version'] == selected['version']
