"""Offline regression tests: real grouping, legacy getter, temporary JobStore.

No production config/state is opened, no Telegram package/client is loaded.
"""
from copy import deepcopy
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any, cast
import json
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

from organizer_control.errors import ValidationError
from organizer_control.jobs import JobStore
from organizer_control.queue_groups import group_downloads, group_jobs
from organizer_control.runtime import OrganizerRuntimeService, TelegramRuntime, _serialize_group

CHAT = -1001234567890
ROOT = Path(__file__).resolve().parents[2]


def job(jid="job-1", *, chat=CHAT, root=10, ids=(10, 11, 12), album="album-1",
        status="downloading", sizes=(100, 300, 600), paths=None, when="2026-01-01T00:00:00Z"):
    message = {"chat_id": chat, "chat_title": "测试频道", "message_id": root,
               "message_ids": list(ids), "media_group_id": album,
               "media": [{"id": str(mid), "file_name": f"{mid}.mp4", "size": size,
                          "type": "video"} for mid, size in zip(ids, sizes)]}
    return {"id": jid, "kind": "telegram_message", "channel_id": "configured-channel",
            "source": {"chat_id": chat, "chat_title": "测试频道", "message_id": root,
                       "media_group_id": album}, "snapshot": {"chat_id": chat},
            "payload": {"stage": "download", "message": message,
                        "media_message_ids": list(ids), "downloaded_media_paths": paths or {}},
            "status": status, "step": "downloading_media", "progress": 30,
            "plugin_id": "emby", "plugin_version": 1, "error": None,
            "created_at": when, "updated_at": when}


def transfer(mid=11, *, chat=CHAT, size=300, done=150, speed=15):
    return {"chat": str(chat), "id": str(mid), "filename": f"{mid}.mp4",
            "save_path": f"/cache/{mid}.mp4", "total_size": size, "downloaded": done,
            "download_progress": 99, "download_speed": speed}


class QueueGroupsTests(unittest.TestCase):
    def test_cross_channel_same_message_and_album_id_never_mix(self):
        tasks = [job(), job("other", chat=-100999)]
        grouped = group_downloads([transfer(), transfer(chat=-100999)], tasks)
        self.assertEqual(2, len(grouped))
        self.assertEqual(2, len({g["id"] for g in grouped}))
        self.assertEqual({CHAT, -100999}, {g["chat_id"] for g in grouped})
        self.assertTrue(all(g["file_count"] == 3 for g in grouped))
        self.assertEqual(2, len(group_jobs(tasks)))

    def test_album_representative_uses_full_sequence_not_active_file(self):
        task = job(root=12, ids=(10, 11, 12))
        grouped = group_downloads([transfer(mid=12, size=600)], [task])[0]
        self.assertEqual(10, grouped["message_id"])
        self.assertEqual("album-1", grouped["media_group_id"])
        self.assertEqual([10, 11, 12], [f["message_id"] for f in grouped["files"]])
        task["source"]["message_id"] = 11
        self.assertEqual(grouped["id"], group_jobs([task])[0]["id"])

    def test_partial_active_file_keeps_completed_and_waiting_members(self):
        task = job(paths={"10": "/does/not/need/to/exist/10.mp4"})
        group = group_downloads([transfer()], [task])[0]
        self.assertEqual(3, group["file_count"])
        self.assertEqual(["completed", "downloading", "queued"], [f["status"] for f in group["files"]])
        self.assertEqual(250, group["downloaded"])
        self.assertEqual(1000, group["total_size"])
        self.assertEqual(25, group["download_progress"])
        self.assertEqual(15, group["download_speed"])
        self.assertEqual(["job-1"], group["job_ids"])

    def test_unknown_size_is_not_zero_or_hundred_percent(self):
        task = job(sizes=(100, 0, 600), paths={"10": "/cache/10.mp4"})
        group = group_downloads([transfer(size=0)], [task])[0]
        self.assertIsNone(group["total_size"])
        self.assertIsNone(group["download_progress"])
        self.assertIsNone(group["files"][1]["size"])
        self.assertIsNone(group["files"][1]["download_progress"])
        complete = job(ids=(10,), sizes=(0,), paths={"10": "/cache/10.mp4"})
        complete["status"] = "organizing"
        group = group_downloads([], [complete])[0]
        self.assertEqual("completed", group["files"][0]["status"])
        self.assertIsNone(group["downloaded"])
        self.assertIsNone(group["download_progress"])

    def test_missing_bytes_do_not_trust_supplied_percent(self):
        raw = transfer()
        raw.pop("downloaded")
        group = group_downloads([raw], [])[0]
        self.assertIsNone(group["downloaded"])
        self.assertIsNone(group["download_progress"])
        self.assertIsNone(group["files"][0]["progress"])

    def test_manifest_size_can_fill_missing_callback_size(self):
        group = group_downloads([transfer(size=None)], [job()])[0]
        self.assertEqual(1000, group["total_size"])
        # The first sequential file is active but has no byte callback yet;
        # unknown bytes must keep the weighted aggregate unknown, not 15%.
        self.assertIsNone(group["download_progress"])
        self.assertIsNone(group["files"][0]["download_progress"])

    def test_duplicate_jobs_and_versions_keep_children_but_dedupe_files(self):
        first = job("old", status="completed", paths={"10": "/old/10.mp4", "11": "/old/11.mp4", "12": "/old/12.mp4"})
        newer = job("new", when="2026-02-01T00:00:00Z")
        newer["plugin_version"] = 2
        newer["payload"]["message"]["media"][0]["file_name"] = "renamed.mp4"
        groups = group_jobs([newer, first])
        self.assertEqual(1, len(groups))
        group = groups[0]
        self.assertEqual(2, len(group["jobs"]))
        self.assertEqual(3, len(group["files"]))
        self.assertEqual(["new", "old"], group["job_ids"])
        self.assertTrue(all(f["job_ids"] == ["new", "old"] for f in group["files"]))
        self.assertEqual(group["id"], group_jobs([first, newer])[0]["id"])
        self.assertEqual(group["files"], group_jobs([first, newer])[0]["files"])

    def test_files_same_name_in_different_messages_not_deduped(self):
        task = job()
        for media in task["payload"]["message"]["media"]:
            media["file_name"] = "same.mp4"
        self.assertEqual(3, group_jobs([task])[0]["file_count"])

    def test_multiple_real_files_same_message_supported(self):
        task = job(ids=(10,), sizes=(100,))
        task["payload"]["message"]["media"].append(
            {"id": "10", "file_name": "attachment.zip", "size": 200, "file_id": "second"})
        group = group_downloads([transfer(10, size=200, done=50)], [task])[0]
        self.assertGreaterEqual(group["file_count"], 2)
        # Do not attribute the observed transfer to an arbitrary sibling.
        self.assertEqual(1, sum(f["downloaded"] == 50 for f in group["files"]))

    def test_legacy_fallback_by_chat_and_message_without_fake_album(self):
        grouped = group_downloads([transfer(10), transfer(11), transfer(10, chat=-100999)], [])
        self.assertEqual(3, len(grouped))
        self.assertTrue(all(g["file_count"] == 1 and g["media_group_id"] is None for g in grouped))
        self.assertEqual(grouped[0]["id"], group_downloads([transfer(10, done=200)], [])[0]["id"])

    def test_missing_chat_does_not_attach_to_matching_job_message(self):
        raw = transfer()
        raw.pop("chat")
        grouped = group_downloads([raw], [job(status="completed")])
        self.assertEqual(1, len(grouped))
        self.assertIsNone(grouped[0]["chat_id"])
        self.assertEqual([], grouped[0]["job_ids"])

    def test_member_job_without_album_joins_unambiguous_album(self):
        member = job("member", root=11, ids=(11,), sizes=(300,), album=None)
        groups = group_jobs([member, job()])
        self.assertEqual(1, len(groups))
        self.assertEqual(10, groups[0]["message_id"])
        self.assertEqual("album-1", groups[0]["media_group_id"])
        self.assertEqual(3, groups[0]["file_count"])

    def test_conflicting_album_membership_falls_back_instead_of_guessing(self):
        groups = group_downloads([transfer()], [job(), job("other", album="conflicting")])
        standalone = [g for g in groups if g["media_group_id"] is None]
        self.assertEqual(1, len(standalone))
        self.assertEqual(11, standalone[0]["message_id"])
        self.assertEqual([], standalone[0]["job_ids"])

    def test_backfill_and_no_identity_jobs_remain_separate_batches(self):
        tasks = [{"id": f"b{i}", "kind": "backfill", "source": {"chat_id": CHAT},
                  "payload": {"spec": {"start_id": 10, "end_id": 20}},
                  "status": "queued", "progress": 0, "step": "waiting_connection"} for i in range(2)]
        tasks += [{"id": "legacy", "kind": "historical", "channel_id": "not-telegram-chat",
                   "source": {"message_id": 10}, "payload": {}, "status": "failed", "error": "old error"}]
        groups = group_jobs(tasks)
        self.assertEqual(3, len(groups))
        self.assertEqual(3, len({g["id"] for g in groups}))
        self.assertTrue(all(g["message_id"] is None or g["chat_id"] is None for g in groups))
        self.assertTrue(all(g["message_id"] is None for g in groups[:2]))
        self.assertEqual([], group_downloads([], tasks))

    def test_status_filters_any_child_without_losing_other_children_or_errors(self):
        failed = job("failed", status="failed")
        failed.update(error="download failed", progress=42, step="runtime_failed")
        completed = job("done", status="completed", when="2026-02-01T00:00:00Z")
        groups = group_jobs([failed, completed], status="completed")
        self.assertEqual(1, len(groups))
        self.assertEqual("failed", groups[0]["status"])
        self.assertEqual(42, groups[0]["progress"])
        self.assertEqual("runtime_failed", groups[0]["step"])
        self.assertEqual({"failed": 1, "completed": 1}, groups[0]["status_counts"])
        self.assertEqual(2, len(groups[0]["jobs"]))
        self.assertEqual("download failed", groups[0]["errors"][0]["error"])
        self.assertEqual(groups, group_jobs([failed, completed], status="failed"))
        self.assertEqual([], group_jobs([failed, completed], status="queued"))
        with self.assertRaises(ValidationError):
            group_jobs([failed], status="not-a-status")

    def test_pure_functions_do_not_mutate_inputs_and_json_is_finite(self):
        tasks, transfers = [job()], [transfer()]
        originals = deepcopy((tasks, transfers))
        grouped = group_jobs(tasks)
        downloads = group_downloads(transfers, tasks)
        grouped[0]["jobs"][0]["payload"]["stage"] = "mutated-copy"
        self.assertEqual(originals, (tasks, transfers))
        json.dumps(downloads, allow_nan=False)
        raw = transfer(size=float("nan"), done=float("inf"))
        group = group_downloads([raw], [])[0]
        self.assertIsNone(group["download_progress"])
        json.dumps(group, allow_nan=False)

    def test_message_ids_do_not_manufacture_caption_only_files(self):
        task = job()
        task["payload"]["message"]["message_ids"].insert(0, 9)
        task["source"]["message_id"] = 9
        group = group_jobs([task])[0]
        self.assertEqual(9, group["message_id"])
        self.assertEqual(3, group["file_count"])

    def test_paths_only_older_payload_still_preserves_actual_file(self):
        task = job()
        task["payload"] = {"media_paths": {"10": "/cache/10.mp4"}}
        group = group_jobs([task])[0]
        self.assertEqual(1, group["file_count"])
        self.assertEqual(10, group["files"][0]["message_id"])
        self.assertIsNone(group["download_progress"])

    def test_completed_unrelated_jobs_are_not_transfer_rows(self):
        self.assertEqual([], group_downloads([], [job(status="completed")]))
        self.assertEqual(1, len(group_downloads([transfer()], [job(status="completed")])))

    def test_complete_callback_stale_speed_is_not_current_throughput(self):
        group = group_downloads([transfer(done=300, speed=999)], [])[0]
        self.assertEqual(0, group["download_speed"])
        self.assertEqual(100, group["download_progress"])

    def test_explicit_downloading_retry_is_not_completed_by_full_byte_count(self):
        previous = job(status="completed", paths={"11": "/cache/11.mp4"})
        current = {**transfer(mid=11, done=300), "status": "downloading"}

        group = group_downloads([current], [previous])[0]
        file = next(f for f in group["files"] if f["message_id"] == 11)

        self.assertEqual("downloading", file["status"])

    def test_downloading_retry_without_byte_callback_keeps_active_status(self):
        previous = job(status="completed", paths={"11": "/cache/11.mp4"})
        current = {**transfer(mid=11), "downloaded": None, "status": "downloading"}

        group = group_downloads([current], [previous])[0]
        file = next(f for f in group["files"] if f["message_id"] == 11)

        self.assertEqual("downloading", file["status"])
        self.assertIsNone(file["downloaded"])
        self.assertIsNone(file["progress"])
        self.assertIsNone(file["download_progress"])
        self.assertIsNone(group["download_progress"])

    def test_missing_status_still_infers_completion_from_full_byte_count(self):
        previous = job(status="completed", paths={"11": "/cache/11.mp4"})
        group = group_downloads([transfer(mid=11, done=300)], [previous])[0]
        file = next(f for f in group["files"] if f["message_id"] == 11)

        self.assertEqual("completed", file["status"])


class RuntimeMessageGroupingTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.jobs = JobStore(Path(self.temp.name) / "jobs.sqlite3", recover=False)
        self.service = OrganizerRuntimeService(None, self.jobs, None)
        # Loading the actual legacy implementation only needs type imports.
        # Replace these imports rather than constructing ANY Telegram client.
        pyrogram = ModuleType("pyrogram")
        pyrogram.Client = object
        app = ModuleType("module.app")
        app.TaskNode = object
        spec = spec_from_file_location("offline_real_download_stat", ROOT / "module" / "download_stat.py")
        self.stat = module_from_spec(spec)
        with patch.dict(sys.modules, {"pyrogram": pyrogram, "module.app": app}):
            spec.loader.exec_module(self.stat)
        self.stat_patch = patch.dict(sys.modules, {"module.download_stat": self.stat})
        self.stat_patch.start()
        self.addCleanup(self.stat_patch.stop)
        class ForbiddenTelegramClient:
            def __getattr__(self, name):
                raise AssertionError("read-only download view touched Telegram: " + name)
        self.runtime = TelegramRuntime(self.service, ForbiddenTelegramClient())

    def persist(self, task):
        keys = ("kind", "channel_id", "source", "snapshot", "payload", "plugin_id", "plugin_version", "status", "step")
        return self.jobs.enqueue(**{k: task[k] for k in keys if k in task})

    def test_real_legacy_getter_and_serialized_album_link_to_persisted_job(self):
        chat = SimpleNamespace(id=CHAT, title="真实序列结构")
        messages = [SimpleNamespace(id=mid, chat=chat, media_group_id="album-real", caption="caption" if mid == 10 else None,
                                    date=None, video=SimpleNamespace(file_name=f"{mid}.mp4", mime_type="video/mp4", file_size=size))
                    for mid, size in [(12, 600), (10, 100), (11, 300)]]
        message = _serialize_group(messages, CHAT)
        task = job(paths={"10": "/cache/10.mp4"})
        task["payload"]["message"] = message
        task["source"].update(message_id=message["message_id"], media_group_id=message["media_group_id"])
        stored = self.persist(task)
        self.stat._download_result.update({CHAT: {11: {"total_size": 300, "down_byte": 150,
                                          "file_name": "/cache/11.mp4", "download_speed": 15, "task_id": 0}}})
        self.stat._total_download_speed = 15
        result = self.runtime.downloads()
        self.assertIs(self.stat._download_result, self.stat.get_download_result())
        self.assertEqual([{"chat": str(CHAT), "id": "11", "filename": "11.mp4", "save_path": "/cache/11.mp4",
                           "total_size": 300, "downloaded": 150, "download_progress": 50.0,
                           "download_speed": 15}], result["downloads"])
        group = result["message_groups"][0]
        self.assertEqual(10, group["message_id"])
        self.assertEqual("album-real", group["media_group_id"])
        self.assertEqual(3, group["file_count"])
        self.assertEqual(25, group["download_progress"])
        self.assertEqual([stored["id"]], group["job_ids"])
        self.assertEqual(15, result["download_speed"])
        self.assertEqual("continue", result["download_state"])

    def test_archive_message_snapshot_keeps_source_link_chat_and_supported_reactions(self):
        chat = SimpleNamespace(id=CHAT, title="来源频道", username="source_channel")
        reactions = SimpleNamespace(results=[
            SimpleNamespace(count=12, reaction=SimpleNamespace(emoji="👍")),
            {"count": 3, "reaction": {"emoticon": "❤️"}},
            SimpleNamespace(count=0, reaction=SimpleNamespace(emoji="🎉")),
        ])
        first = SimpleNamespace(id=42, chat=chat, media_group_id=None, caption="caption",
                                date=None, reactions=reactions,
                                video=SimpleNamespace(file_name="42.mp4", mime_type="video/mp4", file_size=100))
        snapshot = cast(dict[str, Any], _serialize_group([first], CHAT))
        self.assertEqual("来源频道", snapshot["chat_title"])
        self.assertEqual("https://t.me/source_channel/42", snapshot["source_url"])
        self.assertEqual([{"emoji": "👍", "count": 12}, {"emoji": "❤️", "count": 3}],
                         snapshot["reaction_counts"])
        self.assertTrue(snapshot["reaction_counts_checked_at"].endswith("+00:00"))

    def test_unknown_reaction_shape_is_not_fabricated_as_zero(self):
        chat = SimpleNamespace(id=CHAT, title="来源频道")
        message = SimpleNamespace(id=43, chat=chat, media_group_id=None, caption="caption",
                                  date=None, reactions=SimpleNamespace(results="unexpected"))
        snapshot = cast(dict[str, Any], _serialize_group([message], CHAT))
        self.assertNotIn("reaction_counts", snapshot)
        self.assertNotIn("reaction_counts_checked_at", snapshot)
        empty = cast(dict[str, Any], _serialize_group([SimpleNamespace(id=44, chat=chat, media_group_id=None,
                                                   caption="", date=None, reactions=None)], CHAT))
        self.assertEqual([], empty["reaction_counts"])

    def test_no_byte_callback_data_remains_unknown_in_group_but_flat_contract_kept(self):
        self.stat._download_result[CHAT] = {11: {"file_name": "unknown.bin"}}
        result = self.runtime.downloads()
        self.assertEqual(0, result["downloads"][0]["download_progress"])
        self.assertIsNone(result["message_groups"][0]["download_progress"])
        self.assertIsNone(result["message_groups"][0]["downloaded"])

    def test_missing_store_falls_back_without_io_or_telegram(self):
        self.runtime.service = SimpleNamespace()
        self.stat._download_result[CHAT] = {11: {"file_name": "unknown.bin", "total_size": 0, "down_byte": 10}}
        result = self.runtime.downloads()
        self.assertEqual("legacy_only", result["message_groups_context"]["source"])
        self.assertEqual(11, result["message_groups"][0]["message_id"])
        self.assertIsNone(result["message_groups"][0]["download_progress"])

    def test_database_failure_does_not_hide_actual_transfers(self):
        self.runtime.service = SimpleNamespace(job_store=SimpleNamespace(path=Path(self.temp.name) / "missing.sqlite3", _row=lambda r: r))
        self.stat._download_result[CHAT] = {11: {"file_name": "x", "total_size": 100, "down_byte": 10}}
        result = self.runtime.downloads()
        self.assertEqual(1, len(result["downloads"]))
        self.assertEqual(10, result["message_groups"][0]["download_progress"])
        self.assertEqual("OperationalError", result["message_groups_context"]["error"])
        self.assertFalse((Path(self.temp.name) / "missing.sqlite3").exists())

    def test_query_is_read_only_bounded_indexed_and_keeps_old_active_job(self):
        active = self.persist(job())
        # Inexpensive synthetic history in this test's temporary database only.
        # Source rows remain the actual JobStore schema/JSON encoder output.
        with self.jobs._connection() as conn:
            template = conn.execute("SELECT * FROM jobs WHERE id=?", (active["id"],)).fetchone()
            columns = [key for key in template.keys() if key != "seq"]
            sql = "INSERT INTO jobs(" + ",".join(columns) + ") VALUES(" + ",".join("?" for _ in columns) + ")"
            for i in range(300):
                values = dict(template)
                values.update(id=f"synthetic-{i}", status="completed", dedupe_key=f"dedupe-{i}")
                conn.execute(sql, [values[c] for c in columns])
        real_connect = sqlite3.connect
        traced, connects = [], []
        def tracked_connect(*args, **kwargs):
            connects.append((args, kwargs))
            connection = real_connect(*args, **kwargs)
            connection.set_trace_callback(traced.append)
            return connection
        before = self.jobs.get(active["id"])
        with patch("organizer_control.runtime.sqlite3.connect", side_effect=tracked_connect):
            candidates, context = self.runtime._download_group_jobs()
        self.assertTrue(any(j["id"] == active["id"] for j in candidates))
        self.assertEqual(257, len(candidates))
        self.assertLessEqual(context["candidate_count"], context["candidate_limit"])
        self.assertTrue(context["truncated"])
        self.assertTrue(all("mode=ro" in args[0] and kwargs["uri"] for args, kwargs in connects))
        selects = [sql for sql in traced if sql.startswith("SELECT")]
        self.assertEqual(5, len(selects))
        self.assertTrue(all("LIMIT" in sql for sql in selects))
        self.assertFalse(any(word in " ".join(traced).upper() for word in ("INSERT", "UPDATE", "DELETE", "COUNT(")))
        self.assertEqual(before, self.jobs.get(active["id"]))
        with self.jobs._connection() as conn:
            plan = conn.execute("EXPLAIN QUERY PLAN SELECT * FROM jobs WHERE status=? ORDER BY seq DESC LIMIT ?", ("downloading", 129)).fetchall()
        self.assertTrue(any("jobs_status_seq" in str(tuple(row)) for row in plan))

    def test_active_candidate_limit_is_reported_and_safe_fallback_survives(self):
        active = self.persist(job())
        with self.jobs._connection() as conn:
            template = conn.execute("SELECT * FROM jobs WHERE id=?", (active["id"],)).fetchone()
            columns = [key for key in template.keys() if key != "seq"]
            sql = "INSERT INTO jobs(" + ",".join(columns) + ") VALUES(" + ",".join("?" for _ in columns) + ")"
            for i in range(300):
                values = dict(template)
                values.update(id=f"active-{i}", dedupe_key=f"a-{i}", source=json.dumps({"chat_id": CHAT, "message_id": 1000 + i}),
                              payload="{}")
                conn.execute(sql, [values[c] for c in columns])
        self.stat._download_result[CHAT] = {11: {"file_name": "11.mp4", "total_size": 300, "down_byte": 150}}
        result = self.runtime.downloads()
        context = result["message_groups_context"]
        self.assertTrue(context["truncated"])
        self.assertLessEqual(context["candidate_count"], context["candidate_limit"])
        group = next(g for g in result["message_groups"] if g["message_id"] == 11)
        self.assertIsNone(group["media_group_id"])
        self.assertEqual([], group["job_ids"])
        self.assertEqual(50, group["download_progress"])


if __name__ == "__main__":
    unittest.main()
