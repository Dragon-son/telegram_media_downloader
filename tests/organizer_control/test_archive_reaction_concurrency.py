"""Deterministic offline races for reaction snapshots and selected NFO commits."""
import hashlib
import json
import multiprocessing
import os
from pathlib import Path
import queue
import shutil
import sys
import threading
import traceback
from types import SimpleNamespace
import xml.etree.ElementTree as ET

import pytest

from organizer import OrganizerEngine
from organizer._filesystem import SecureFS
from organizer.packages import PackageCatalog
from organizer_control import ConfigStore, JobStore
from organizer_control.errors import ConflictError, UnavailableError
from organizer_control.service import ManagementService


RULE = '''
def parse(message, options):
    return {"metadata": {"title": "Race fixture"}}
def plan(message, parsed, options):
    return {"items": [{"key": "race-item", "title": "Race fixture",
        "directory": "Fixtures/race-item", "files": [
            {"path": "fixture.nfo", "role": "nfo", "text":
             "<movie><rating>4.5</rating><customrating>PG</customrating></movie>"},
            {"path": "keep.txt", "role": "text", "text": "unchanged"}
        ]}]}
'''
SOURCE = {"chat_id": -1001234567890, "message_id": 42, "chat_title": "Fixture source",
          "source_url": "https://t.me/fixture_source/42", "caption": "Race fixture", "media": []}
LOCK = ".organizer/reaction-refresh.lock"


def _service(root, namespace=None):
    # Each call loads a separate provider module, engine and JobStore. A Python
    # service/module-local mutex cannot satisfy these regressions.
    packages = PackageCatalog(root=Path(__file__).resolve().parents[2] / "plugins")
    engine = OrganizerEngine(root / "engine", packages=packages)
    jobs = JobStore(root / "jobs.sqlite3", recover=False)
    state = root / ("control-" + str(namespace) if namespace is not None else "control")
    return ManagementService(ConfigStore(state / "config.yaml", packages=packages),
                             engine, jobs, state_dir=state)


def _api(service):
    provider = service.packages.get("emby").hooks
    return sys.modules[provider.__package__ + ".api"]


def _value(count):
    return {**SOURCE, "reaction_counts": [{"emoji": "👍", "count": count}],
            "reaction_counts_checked_at": "2026-12-04T06:{:02d}:00+00:00".format(
                1 if count == 11 else 2)}


@pytest.fixture
def archive(tmp_path):
    service = _service(tmp_path)
    saved = service.engine.plugins.create("race-rule", "Race fixture", "fixture.py", RULE,
                                          package_id="emby")
    output = tmp_path / "library"
    result = service.engine.organize("race-rule", SOURCE, {}, output,
                                     {"plugin_version": saved["version"]})
    job = service.jobs.enqueue("organize", source=SOURCE, snapshot={"output_dir": str(output)},
                               plugin_id="race-rule", plugin_version=saved["version"])
    job = service.jobs.update(job["id"], status="completed", result=result)
    entry = service.archives()["archives"][0]
    return SimpleNamespace(root=tmp_path, service=service, output=output, job=job,
                           archive_id=entry["archive_id"],
                           nfo=Path(result["items"][0]["files"][0]["path"]))


def _run_refresh(root, archive_id, count, mode, entered, release, attempting,
                 sqlite_written, finished, results):
    """Run in an independent service/thread or process; all waits are bounded."""
    try:
        service = _service(Path(root), namespace=count)
        api = _api(service)
        original_nfo = api._update_nfo_rating
        original_persist = api.persist_reactions
        original_write = service.jobs.update_archive_reactions

        def gated_nfo(*args, **kwargs):
            if count == 11:
                entered.set()  # A has saved/read back SQLite, not touched NFO.
                if not release.wait(10):
                    raise AssertionError("A timed out at the post-SQL/pre-NFO boundary")
            return original_nfo(*args, **kwargs)

        def persist(*args, **kwargs):
            attempting.set()  # Remote fetch/validation has already completed.
            return original_persist(*args, **kwargs)

        def write(*args, **kwargs):
            result = original_write(*args, **kwargs)
            sqlite_written.set()
            return result

        api._update_nfo_rating = gated_nfo
        api.persist_reactions = persist
        service.jobs.update_archive_reactions = write
        service.runtime = SimpleNamespace(refresh_archive_reactions=lambda *_: _value(count))
        if mode == "single":
            result = service.archive_action(archive_id, "refresh_reactions", {})
            assert result["nfo_rating"] == ("1.1" if count == 11 else "9.2")
        else:
            preview = service.archive_action_preview("emby", "refresh_reactions")
            request_id = "b" * 32
            service.start_archive_action("emby", "refresh_reactions", {
                "scope": "plugin_all", "confirm": True, "request_id": request_id,
                "expected_revision": preview["expected_revision"],
            })
            service.archive_actions._thread.join(10)
            assert not service.archive_actions._thread.is_alive(), "batch worker did not finish"
            result = service.archive_actions.get(request_id)
            assert (result["status"], result["succeeded"], result["failed"],
                    result["unavailable"]) == ("completed", 1, 0, 0), result
        results.put({"count": count, "pid": os.getpid(), "ok": True})
    except BaseException:
        results.put({"count": count, "ok": False, "error": traceback.format_exc()})
    finally:
        finished.set()


def _assert_indexed_rating(archive, expected):
    assert ET.parse(archive.nfo).getroot().findtext("rating") == expected
    assert ET.parse(archive.nfo).getroot().findtext("customrating") == "PG"
    index = json.loads((archive.output / ".organizer/index.json").read_bytes())
    record = next(record for manifest in index["archives"].values()
                  for item in manifest["items"] for record in item["files"]
                  if record.get("role") == "nfo")
    data = archive.nfo.read_bytes()
    assert record["size"] == len(data)
    assert record["sha256"] == hashlib.sha256(data).hexdigest()
    assert (archive.nfo.parent / "keep.txt").read_bytes() == b"unchanged"


@pytest.mark.parametrize("execution", ["thread", "process"])
@pytest.mark.parametrize("second_mode", ["single", "batch"])
def test_same_root_serializes_sqlite_through_nfo_readback(archive, execution, second_mode):
    """Old code: A saves 11, B saves 92/finishes, A publishes stale 1.1."""
    ctx = multiprocessing.get_context("fork") if execution == "process" else None
    event = ctx.Event if ctx else threading.Event
    results = ctx.Queue() if ctx else queue.Queue()
    entered, release = event(), event()
    attempting_a, attempting_b = event(), event()
    written_a, written_b = event(), event()
    finished_a, finished_b = event(), event()
    worker = ctx.Process if ctx else threading.Thread
    first = worker(target=_run_refresh, args=(str(archive.root), archive.archive_id, 11,
                   "single", entered, release, attempting_a, written_a, finished_a, results), daemon=True)
    second = worker(target=_run_refresh, args=(str(archive.root), archive.archive_id, 92,
                    second_mode, entered, release, attempting_b, written_b, finished_b, results), daemon=True)
    started = []
    try:
        first.start()
        started.append(first)
        assert entered.wait(8), "A did not reach the real post-SQL/pre-NFO boundary"
        assert written_a.is_set()
        second.start()
        started.append(second)
        # B must be able to finish its remote request while A holds the file
        # lock, but cannot durably replace SQLite before A's NFO/readback ends.
        assert attempting_b.wait(8), "B could not fetch outside the reaction file lock"
        early_write = written_b.wait(0.75)
        if early_write:
            # On the broken implementation, force B to finish its NFO commit
            # before A resumes, reproducing two successes with SQLite=92/NFO=1.1.
            assert finished_b.wait(8), "B wrote SQLite but did not finish its NFO commit"
        release.set()
        for task in started:
            task.join(10)
            assert not task.is_alive(), "reaction refresh deadlocked"
        outcomes = [results.get(timeout=2) for _ in started]
        assert all(result["ok"] for result in outcomes), outcomes
        if ctx:
            assert all(task.exitcode == 0 for task in started)
            assert len({result["pid"] for result in outcomes}) == 2
        stored = archive.service.jobs.get(archive.job["id"])["result"]["source"]
        assert stored["reaction_counts"] == [{"emoji": "👍", "count": 92}]
        _assert_indexed_rating(archive, "9.2")
        assert not early_write, "B overwrote SQLite while A still had an unpublished NFO"
    finally:
        release.set()
        for task in started:
            task.join(2)
            if ctx and task.is_alive():
                task.terminate()
                task.join(2)
        if ctx:
            results.close()
            results.join_thread()


@pytest.mark.parametrize("changed_target", ["source", "output_root", "root_inode"])
def test_waiting_refresh_revalidates_source_and_root_after_acquiring_lock(archive, changed_target):
    service = _service(archive.root)
    fetched, finished = threading.Event(), threading.Event()
    result = queue.Queue()
    original = archive.nfo.read_bytes()
    service.runtime = SimpleNamespace(refresh_archive_reactions=lambda *_: (
        fetched.set() or _value(11)))

    def run():
        try:
            service.archive_action(archive.archive_id, "refresh_reactions", {})
            result.put(None)
        except BaseException as exc:
            result.put(exc)
        finally:
            finished.set()

    thread = threading.Thread(target=run, daemon=True)
    try:
        with SecureFS(archive.output, create=False) as fs, fs.lock(LOCK):
            thread.start()
            assert fetched.wait(5), "Telegram request must not wait for the file lock"
            assert not finished.wait(0.5), "request ignored the existing root lock"
            changed_job = archive.service.jobs.get(archive.job["id"])
            if changed_target == "source":
                changed_job["result"]["source"]["message_id"] = 99
                archive.service.jobs.update(archive.job["id"], result=changed_job["result"])
            elif changed_target == "output_root":
                # Make a second genuinely valid root and persisted target, not
                # just an invalid pathname that would fail before root binding.
                new_root = archive.root / "other-library"
                shutil.copytree(archive.output, new_root)
                old, new = str(archive.output), str(new_root)

                def relocate(value):
                    if isinstance(value, str) and value.startswith(old + "/"):
                        return new + value[len(old):]
                    if isinstance(value, list):
                        return [relocate(item) for item in value]
                    if isinstance(value, dict):
                        return {key: relocate(item) for key, item in value.items()}
                    return value

                index_path = new_root / ".organizer/index.json"
                index_path.write_text(json.dumps(relocate(json.loads(index_path.read_bytes()))))
                snapshot = {**changed_job["snapshot"], "output_dir": str(new_root)}
                # Simulate an administrative durable replacement of the job
                # snapshot, outside the ordinary immutable-snapshot updater.
                with archive.service.jobs._connection() as db:
                    db.execute('UPDATE jobs SET snapshot=?,result=? WHERE id=?',
                               (json.dumps(snapshot), json.dumps(relocate(changed_job["result"])),
                                archive.job["id"]))
            else:
                # Same root string, different real directory inode. The waiter
                # still owns a lock descriptor in the original directory.
                previous = archive.root / "previous-library"
                archive.output.rename(previous)
                shutil.copytree(previous, archive.output)
    finally:
        if thread.ident is not None:
            thread.join(5)
    assert not thread.is_alive()
    assert isinstance(result.get(timeout=1), ConflictError)
    stored = archive.service.jobs.get(archive.job["id"])["result"]["source"]
    assert stored["message_id"] == (99 if changed_target == "source" else 42)
    assert "reaction_counts" not in stored
    assert archive.nfo.read_bytes() == original


def test_reaction_lock_symlink_fails_closed_before_sqlite_write(archive):
    outside = archive.root / "outside-lock"
    outside.write_bytes(b"do not touch")
    (archive.output / LOCK).symlink_to(outside)
    before = archive.service.jobs.get(archive.job["id"])["result"]
    nfo = archive.nfo.read_bytes()
    archive.service.runtime = SimpleNamespace(refresh_archive_reactions=lambda *_: _value(11))
    with pytest.raises(UnavailableError):
        archive.service.archive_action(archive.archive_id, "refresh_reactions", {})
    assert archive.service.jobs.get(archive.job["id"])["result"] == before
    assert archive.nfo.read_bytes() == nfo
    assert outside.read_bytes() == b"do not touch"


@pytest.mark.parametrize("existing_rating", ["4.5", "1.1"])
def test_emby_modified_nfo_preserves_external_movie_metadata(archive, existing_rating):
    # Model Emby's normal scan: the owned generated file has valid new movie
    # metadata but its historical index digest is no longer its current digest.
    external = (
        b'<?xml version="1.0" encoding="UTF-8"?>\n'
        b'<movie><!--Emby scan--><rating>' + existing_rating.encode() + b'</rating>'
        b'<customrating>TV-MA</customrating><lockdata>true</lockdata>'
        b'<uniqueid type="tmdb" default="true">1234</uniqueid>'
        b'<plot>A &amp; B</plot></movie>'
    )
    archive.nfo.write_bytes(external)
    before_index = (archive.output / ".organizer/index.json").read_bytes()
    archive.service.runtime = SimpleNamespace(refresh_archive_reactions=lambda *_: _value(11))
    result = archive.service.archive_action(archive.archive_id, "refresh_reactions", {})
    assert result["nfo_rating"] == "1.1"
    assert archive.nfo.read_bytes() == external.replace(
        b'<rating>' + existing_rating.encode() + b'</rating>', b'<rating>1.1</rating>')
    root = ET.parse(archive.nfo).getroot()
    assert root.findtext("customrating") == "TV-MA"
    assert root.findtext("lockdata") == "true"
    assert root.findtext("uniqueid") == "1234"
    index = json.loads((archive.output / ".organizer/index.json").read_bytes())
    record = next(record for manifest in index["archives"].values()
                  for item in manifest["items"] for record in item["files"]
                  if record.get("role") == "nfo")
    assert record["size"] == len(archive.nfo.read_bytes())
    assert record["sha256"] == hashlib.sha256(archive.nfo.read_bytes()).hexdigest()
    assert before_index != (archive.output / ".organizer/index.json").read_bytes()
    assert (archive.nfo.parent / "keep.txt").read_bytes() == b"unchanged"
    assert archive.service.jobs.get(archive.job["id"])["result"]["source"][
        "reaction_counts"] == [{"emoji": "👍", "count": 11}]


def test_two_scanner_modified_nfos_are_matched_in_transform_order(archive):
    service = archive.service
    previous = service.engine.plugins.get("race-rule")
    rule = RULE.replace('{"path": "keep.txt", "role": "text", "text": "unchanged"}',
        '{"path": "second.nfo", "role": "nfo", "text": '
        '"<movie><rating>4.5</rating><customrating>PG</customrating></movie>"},'
        '{"path": "keep.txt", "role": "text", "text": "unchanged"}')
    saved = service.engine.plugins.update("race-rule", rule, expected_version=previous["version"])
    result = service.engine.organize("race-rule", SOURCE, {}, archive.output,
                                      {"plugin_version": saved["version"]})
    service.jobs.update(archive.job["id"], result=result)
    paths = [Path(file["path"]) for file in result["items"][0]["files"] if file.get("role") == "nfo"]
    assert len(paths) == 2
    external = []
    for index, path in enumerate(paths):
        data = path.read_bytes().replace(b'</movie>',
            ('<lockdata>true</lockdata><uniqueid>external-{}</uniqueid></movie>'.format(index)).encode())
        path.write_bytes(data)
        external.append(data)
    service.runtime = SimpleNamespace(refresh_archive_reactions=lambda *_: _value(11))
    archive_id = service.archives()["archives"][0]["archive_id"]
    assert service.archive_action(archive_id, "refresh_reactions", {})["nfo_rating"] == "1.1"
    for path, data in zip(paths, external):
        assert path.read_bytes() == data.replace(b'<rating>4.5</rating>', b'<rating>1.1</rating>')
    index = json.loads((archive.output / ".organizer/index.json").read_bytes())
    records = [record for manifest in index["archives"].values()
               for item in manifest["items"] for record in item["files"] if record.get("role") == "nfo"]
    for record, path in zip(records, paths):
        assert record["relative_path"] == path.relative_to(archive.output).as_posix()
        assert record["size"] == len(path.read_bytes())
        assert record["sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.mark.parametrize("overwritten", ["snapshot", "nfo", "nfo_bytes"])
def test_post_commit_readback_does_not_claim_success_after_external_overwrite(archive, monkeypatch, overwritten):
    service = archive.service
    api = _api(service)
    update = api._update_nfo_rating

    def overwrite_after_update(service, saved_job, index, rating):
        committed = update(service, saved_job, index, rating)
        if overwritten == "snapshot":
            service.jobs.update_archive_reactions(
                saved_job["id"], index, expected_chat_id=SOURCE["chat_id"],
                expected_message_id=SOURCE["message_id"], source_updates={
                    "reaction_counts": _value(92)["reaction_counts"],
                    "reaction_counts_checked_at": _value(92)["reaction_counts_checked_at"],
                })
        elif overwritten == "nfo":
            reference, root = api.deletion_target(saved_job, index, service.config.read())
            service.engine.update_archive_text(root, reference, index, role="nfo",
                transform=lambda data: api.set_direct_rating(data, "9.2"))
        else:
            # A scanner can change the real file without changing engine index.
            archive.nfo.write_bytes(api.set_direct_rating(archive.nfo.read_bytes(), "9.2"))
        return committed

    monkeypatch.setattr(api, "_update_nfo_rating", overwrite_after_update)
    service.runtime = SimpleNamespace(refresh_archive_reactions=lambda *_: _value(11))
    with pytest.raises((ConflictError, UnavailableError)) as raised:
        service.archive_action(archive.archive_id, "refresh_reactions", {})
    assert getattr(raised.value, "reaction_snapshot_saved", False)
    stored = service.jobs.get(archive.job["id"])["result"]["source"]
    expected_count = 92 if overwritten == "snapshot" else 11
    assert stored["reaction_counts"] == [{"emoji": "👍", "count": expected_count}]
    if overwritten == "nfo_bytes":
        assert ET.parse(archive.nfo).getroot().findtext("rating") == "9.2"
    else:
        _assert_indexed_rating(archive, "1.1" if overwritten == "snapshot" else "9.2")
