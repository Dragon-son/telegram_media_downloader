"""Trusted multi-file backends load only from their own catalog package root."""
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import shutil
import sys
import threading
from types import ModuleType
import uuid

import pytest

from organizer import OrganizerEngine
from organizer.errors import OrganizerError
from organizer.packages import PackageCatalog
from organizer_control.config import ConfigStore
from organizer_control.errors import ValidationError


NOTES_RULE = '''def parse(message, options):
    return {'metadata': {'title': options.get('prefix', '') + 'note', 'author': '', 'plot': ''}}

def plan(message, parsed, options):
    return {'items': [{'key': 'text', 'directory': 'notes/entry', 'files': [
        {'path': 'note.txt', 'text': parsed['metadata']['title'], 'role': 'document'}
    ]}]}
'''


def _manifest(root, plugin_id='notes'):
    package = root / plugin_id
    package.mkdir(parents=True)
    (package / 'manifest.json').write_text(json.dumps({
        'id': plugin_id, 'name': plugin_id, 'package_version': '1.0.0',
        'api_version': 1, 'schema_version': 1, 'backend': 'provider.py',
        'legacy_owner': False, 'assets': {'scripts': [], 'styles': []},
        'channel_fields': [{'key': 'prefix', 'type': 'text', 'default': ''}],
    }), encoding='utf-8')
    return package


def _notes_schema(package, prefix=''):
    schemas = package / 'schemas'
    schemas.mkdir(exist_ok=True)
    (schemas / '__init__.py').write_text('from .options import validate\n', encoding='utf-8')
    (schemas / 'options.py').write_text(
        'from collections.abc import Mapping\n'
        'DEFAULT_OPTIONS = ' + repr({'prefix': prefix}) + '\n\n'
        'def validate(value):\n'
        '    if not isinstance(value, Mapping) or set(value) - {"prefix"}:\n'
        '        raise ValueError("unsupported notes options")\n'
        '    prefix = value.get("prefix", DEFAULT_OPTIONS["prefix"])\n'
        '    if not isinstance(prefix, str) or len(prefix) > 40:\n'
        '        raise ValueError("prefix must be bounded text")\n'
        '    return {"prefix": prefix}\n', encoding='utf-8')


def _notes(package, prefix=''):
    _notes_schema(package, prefix)
    (package / 'provider.py').write_text(
        'from .schemas import validate\n'
        'from .schemas import options as option_schema\n\n'
        'def validate_options(value):\n'
        '    return validate(value)\n\n'
        'def default_options():\n'
        '    return dict(option_schema.DEFAULT_OPTIONS)\n', encoding='utf-8')


def _copy_emby(root, rating):
    original = Path(__file__).resolve().parents[2] / 'plugins' / 'emby'
    package = root / 'emby'
    shutil.copytree(original, package, ignore=shutil.ignore_patterns('defaults', '__pycache__'))
    schema = package / 'schemas' / 'options.py'
    source = schema.read_text(encoding='utf-8')
    previous = "DEFAULT_OPTIONS = {'rating': ''}"
    assert source.count(previous) == 1
    schema.write_text(source.replace(previous, 'DEFAULT_OPTIONS = ' + repr({'rating': rating})),
                      encoding='utf-8')
    return package


def _namespace_modules(namespace):
    return {name: module for name, module in tuple(sys.modules.items())
            if name == namespace or name.startswith(namespace + '.')}


def _control(monkeypatch):
    name = '_package_backend_loading_test_' + uuid.uuid4().hex
    control = ModuleType(name)
    monkeypatch.setitem(sys.modules, name, control)
    return name, control


def test_single_file_second_package_control(tmp_path):
    package = _manifest(tmp_path / 'packages')
    (package / 'provider.py').write_text(
        'def validate_options(value):\n    return dict(value)\n', encoding='utf-8')
    assert PackageCatalog(package.parent).get('notes').hooks.validate_options(
        {'prefix': 'ok-'}) == {'prefix': 'ok-'}


def test_multifile_second_package_imports_its_relative_schema(tmp_path):
    package = _manifest(tmp_path / 'packages')
    _notes(package)
    before_path = list(sys.path)
    hooks = PackageCatalog(package.parent).get('notes').hooks
    assert hooks.validate_options({'prefix': 'ok-'}) == {'prefix': 'ok-'}
    assert Path(hooks.__file__) == package / 'provider.py'
    assert Path(hooks.option_schema.__file__) == package / 'schemas' / 'options.py'
    assert hooks.__path__ == [str(package)]
    assert hooks.__spec__.submodule_search_locations == [str(package)]
    assert sys.modules[hooks.__name__] is hooks
    assert sys.path == before_path
    with pytest.raises(ValueError, match='prefix must be bounded text'):
        hooks.validate_options({'prefix': 17})


def test_copied_emby_catalog_uses_its_own_schema_not_global_schema(tmp_path):
    package = _copy_emby(tmp_path / 'packages', 'R')
    hooks = PackageCatalog(package.parent).get('emby').hooks
    assert hooks.default_options() == {'rating': 'R'}
    assert hooks.validate_options({}) == {'rating': 'R'}
    assert Path(hooks.option_schema.__file__) == package / 'schemas' / 'options.py'


def test_multifile_notes_works_through_config_preview_and_real_generated_io(tmp_path):
    package = _manifest(tmp_path / 'packages')
    _notes(package)
    catalog = PackageCatalog(package.parent)
    state = tmp_path / 'state'
    config = ConfigStore(tmp_path / 'config.yaml', packages=catalog, plugin_state_dir=state)
    channel = config.save_channel({'chat_id': '@synthetic_multifile_notes', 'organizer': 'notes',
                                   'plugin_options': {'prefix': 'owned-'}})
    assert channel['plugin_options'] == {'prefix': 'owned-'}
    engine = OrganizerEngine(state, packages=catalog)
    saved = engine.plugins.create('notes', 'Notes rule', 'notes.py', NOTES_RULE)
    message = {'chat_id': 123, 'message_id': 1, 'caption': 'synthetic', 'media': []}
    options = dict(channel['plugin_options'], plugin_version=saved['version'])
    preview = engine.preview('notes', message, options)
    assert preview['metadata']['title'] == 'owned-note'
    result = engine.organize('notes', message, {}, tmp_path / 'out', options)
    assert Path(result['items'][0]['document']).read_text(encoding='utf-8') == 'owned-note'
    before = config.path.read_bytes()
    with pytest.raises(ValidationError):
        config.save_channel({'plugin_options': {'prefix': 17}}, channel['id'])
    assert config.path.read_bytes() == before
    with pytest.raises(OrganizerError):
        engine.preview('notes', message, {'prefix': 17})


@pytest.mark.parametrize('load_order', [(0, 1), (1, 0)])
def test_two_catalog_roots_keep_emby_schemas_migrations_and_api_local(tmp_path, monkeypatch, load_order):
    from plugins.emby.schemas import options as global_options

    roots = [tmp_path / 'one', tmp_path / 'two']
    ratings = ['R', 'PG-13']
    packages = [_copy_emby(root, rating) for root, rating in zip(roots, ratings)]
    catalogs = [PackageCatalog(root) for root in roots]
    hooks_by_root = {}
    before_path = list(sys.path)
    for index in load_order:
        package = packages[index]
        hooks = catalogs[index].get('emby').hooks
        hooks_by_root[index] = hooks
        assert hooks.default_options() == {'rating': ratings[index]}
        assert hooks.validate_options({}) == {'rating': ratings[index]}
        assert hooks.channel_options({}) == {'rating': ratings[index]}
        assert Path(hooks.__file__) == package / 'provider.py'
        assert Path(hooks.option_schema.__file__) == package / 'schemas' / 'options.py'
        assert Path(hooks.archive_schema.__file__) == package / 'schemas' / 'archive.py'
        schemas = sys.modules[hooks.__name__ + '.schemas']
        assert Path(schemas.__file__) == package / 'schemas' / '__init__.py'
        migrations = sys.modules[hooks.archive_schema.migrate_archive.__module__]
        assert migrations.__name__ == hooks.__name__ + '.migrations'
        assert Path(migrations.__file__) == package / 'migrations' / '__init__.py'
        assert migrations.migrate_archive({'rating': ratings[index]}) == {
            'schema_version': 1, 'rating': ratings[index]}
        api = sys.modules[hooks._source_message_link.__module__]
        assert api.__name__ == hooks.__name__ + '.api'
        assert Path(api.__file__) == package / 'api.py'
        assert api._source_message_link({'chat_id': -10012345, 'message_id': 8}) == 'https://t.me/c/12345/8'
        expected = {'root': str(package), 'job_id': 19, 'index': 0}

        def refresh(service, job_id, item_index, expected=expected):
            assert service is None and (job_id, item_index) == (19, 0)
            return expected

        monkeypatch.setattr(api, 'refresh_reactions', refresh)
        assert hooks.archive_action(None, 19, 0, 'refresh_reactions', {}) == expected
        assert catalogs[index].get('emby').hooks is hooks
    assert hooks_by_root[0].__name__ != hooks_by_root[1].__name__
    for index, hooks in hooks_by_root.items():
        assert hooks.default_options() == {'rating': ratings[index]}
        assert sys.modules[hooks.__name__] is hooks
    assert global_options.DEFAULT_OPTIONS == {'rating': ''}
    assert Path(global_options.__file__) == Path(__file__).resolve().parents[2] / 'plugins/emby/schemas/options.py'
    assert sys.path == before_path


def test_failed_load_cleans_its_namespace_and_recovers_without_stale_schema(tmp_path):
    root = tmp_path / 'packages'
    peer_root = _manifest(root, 'peer')
    _notes(peer_root, 'peer-')
    peer = PackageCatalog(root).get('peer').hooks
    peer_modules = _namespace_modules(peer.__name__)
    package = _manifest(root)
    _notes_schema(package, 'stale-')
    (package / 'provider.py').write_text(
        'from pathlib import Path\n'
        'Path(__file__).with_name("attempt.txt").write_text(__name__, encoding="utf-8")\n'
        'from .schemas import validate\n'
        'from .missing import restored\n\n'
        'def validate_options(value):\n'
        '    return validate(value)\n', encoding='utf-8')
    owned = PackageCatalog(root).get('notes')
    with pytest.raises(ModuleNotFoundError) as failure:
        owned.hooks
    failed_namespace = (package / 'attempt.txt').read_text(encoding='utf-8')
    assert failure.value.name == failed_namespace + '.missing'
    assert _namespace_modules(failed_namespace) == {}
    assert owned._hooks is ...
    assert _namespace_modules(peer.__name__) == peer_modules
    assert peer.validate_options({}) == {'prefix': 'peer-'}
    _notes_schema(package, 'recovered-')
    (package / 'missing.py').write_text('restored = True\n', encoding='utf-8')
    hooks = owned.hooks
    assert hooks.validate_options({}) == {'prefix': 'recovered-'}
    assert hooks.__name__ != failed_namespace
    assert owned.hooks is hooks
    assert sys.modules[hooks.__name__] is hooks
    assert _namespace_modules(failed_namespace) == {}
    assert _namespace_modules(peer.__name__) == peer_modules


def test_concurrent_hooks_publish_one_fully_initialized_cached_module(tmp_path, monkeypatch):
    package = _manifest(tmp_path / 'packages')
    _notes_schema(package, 'shared-')
    control_name, control = _control(monkeypatch)
    control.started = threading.Event()
    control.release = threading.Event()
    control.names = []
    (package / 'provider.py').write_text(
        'import ' + control_name + ' as control\n'
        'control.names.append(__name__)\n'
        'control.started.set()\n'
        'if not control.release.wait(5):\n'
        '    raise RuntimeError("backend test release timeout")\n'
        'from .schemas import validate\n'
        'READY = True\n\n'
        'def validate_options(value):\n'
        '    return validate(value)\n', encoding='utf-8')
    owned = PackageCatalog(package.parent).get('notes')
    workers = 6
    start = threading.Barrier(workers + 1)

    def load():
        start.wait(timeout=5)
        return owned.hooks

    before_path = list(sys.path)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(load) for _ in range(workers)]
        try:
            start.wait(timeout=5)
            assert control.started.wait(5)
            assert len(control.names) == 1
            assert sys.modules.get(control.names[0]) is not None
            assert owned._hooks is ...
            assert not any(future.done() for future in futures)
        finally:
            control.release.set()
        hooks = [future.result(timeout=5) for future in futures]
    assert len(control.names) == 1
    assert all(module is hooks[0] and module.READY for module in hooks)
    assert hooks[0].validate_options({}) == {'prefix': 'shared-'}
    assert owned.hooks is hooks[0]
    assert sys.modules[hooks[0].__name__] is hooks[0]
    assert sys.path == before_path


@pytest.mark.parametrize('peer_finished_first', [False, True], ids=['peer-loading', 'peer-loaded'])
def test_failed_catalog_load_does_not_remove_another_catalogs_same_path_modules(
        tmp_path, monkeypatch, peer_finished_first):
    package = _manifest(tmp_path / 'packages')
    _notes_schema(package, 'isolated-')
    control_name, control = _control(monkeypatch)
    control.names = []
    control.lock = threading.Lock()
    control.started = [threading.Event(), threading.Event()]
    control.release = [threading.Event(), threading.Event()]

    def allocate(namespace):
        with control.lock:
            slot = len(control.names)
            control.names.append(namespace)
            return slot

    control.allocate = allocate
    (package / 'provider.py').write_text(
        'import ' + control_name + ' as control\n'
        'slot = control.allocate(__name__)\n'
        'from .schemas import validate\n'
        'control.started[slot].set()\n'
        'if not control.release[slot].wait(5):\n'
        '    raise RuntimeError("backend test release timeout")\n'
        'if slot == 0:\n'
        '    raise RuntimeError("intentional backend load failure")\n\n'
        'def validate_options(value):\n'
        '    return validate(value)\n', encoding='utf-8')
    failed_package = PackageCatalog(package.parent).get('notes')
    peer_package = PackageCatalog(package.parent).get('notes')
    with ThreadPoolExecutor(max_workers=2) as pool:
        failed = pool.submit(lambda: failed_package.hooks)
        try:
            assert control.started[0].wait(5)
            successful = pool.submit(lambda: peer_package.hooks)
            assert control.started[1].wait(5)
            failed_namespace, peer_namespace = control.names
            assert failed_namespace != peer_namespace
            peer_modules = _namespace_modules(peer_namespace)
            assert peer_namespace + '.schemas.options' in peer_modules
            if peer_finished_first:
                control.release[1].set()
                hooks = successful.result(timeout=5)
            control.release[0].set()
            with pytest.raises(RuntimeError, match='intentional backend load failure'):
                failed.result(timeout=5)
            assert failed_package._hooks is ...
            assert _namespace_modules(failed_namespace) == {}
            assert _namespace_modules(peer_namespace) == peer_modules
            if not peer_finished_first:
                control.release[1].set()
                hooks = successful.result(timeout=5)
        finally:
            for release in control.release:
                release.set()
    assert peer_package.hooks is hooks
    assert sys.modules[peer_namespace] is hooks
    assert hooks.validate_options({}) == {'prefix': 'isolated-'}
    assert _namespace_modules(peer_namespace) == peer_modules
