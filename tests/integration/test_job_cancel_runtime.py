"""Runtime cancellation through a manually driven worker loop."""
import asyncio
import threading
from pathlib import Path
from types import SimpleNamespace

from organizer_control.jobs import JobStore
from organizer_control.runtime import OrganizerRuntimeService, TelegramRuntime


CHAT = -100555


class FakeConfig:
    def __init__(self):
        self._channels = [{"id": "channel", "chat_id": CHAT, "enabled": True,
                           "organizer": "plugin", "authors": [], "output_dir": "/tmp/organizer-cancel-output",
                           "media_types": ["video"]}]

    def channels(self):
        return list(self._channels)


class FakePlugins:
    def get(self, _identifier):
        return {"version": 1}


class FakeEngine:
    plugins = FakePlugins()

    def preview(self, _identifier, _message, options=None):
        return {"metadata": {"author": ""}, "plugin_version": options["plugin_version"]}

    def organize(self, _identifier, _message, _media_paths, _output_dir, _options):
        return {"items": []}


class FakeClient:
    is_connected = True

    async def get_messages(self, chat_id, message_ids):
        assert chat_id == CHAT
        ids = [message_ids] if isinstance(message_ids, int) else message_ids
        return [SimpleNamespace(id=mid, chat=SimpleNamespace(id=CHAT), chat_id=CHAT,
                                 empty=False) for mid in ids]


def test_manual_process_watches_persisted_cancel_and_next_job_runs(tmp_path):
    async def scenario():
        store = JobStore(Path(tmp_path) / "jobs.sqlite3")
        service = OrganizerRuntimeService(FakeConfig(), store, FakeEngine())
        started = asyncio.Event()
        stopped = asyncio.Event()
        calls = []

        async def download(_client, message, _node):
            calls.append(message.id)
            if len(calls) == 1:
                started.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    stopped.set()
                return {"status": "success", "path": str(tmp_path / "never-publish")}
            path = tmp_path / "cache.bin"
            path.write_bytes(b"preserve")
            return {"status": "success", "path": str(path)}

        runtime = TelegramRuntime(service, FakeClient(), legacy_download=download)
        payload = {"stage": "download", "message": {"chat_id": CHAT, "message_id": 1,
                   "media": [{"id": "1", "type": "video", "size": 7}]},
                   "media_message_ids": [1]}
        first = store.enqueue("telegram_message", "channel", payload,
                              source={"chat_id": CHAT, "message_id": 1},
                              snapshot={"chat_id": CHAT, "organizer": "plugin"},
                              plugin_id="plugin", plugin_version=1, dedupe_key="first")
        second = store.enqueue("telegram_message", "channel", {**payload, "message": {**payload["message"], "message_id": 2},
                              "media_message_ids": [2]}, source={"chat_id": CHAT, "message_id": 2},
                              snapshot={"chat_id": CHAT, "organizer": "plugin"},
                              plugin_id="plugin", plugin_version=1, dedupe_key="second")

        first_run = asyncio.create_task(runtime.process_pending_once())
        await asyncio.wait_for(started.wait(), 1)
        assert store.get(first["id"])["status"] == "downloading"

        # Do not call a private runtime finalizer: this is an external durable request.
        store.cancel(first["id"])
        await asyncio.wait_for(stopped.wait(), 1)
        assert await asyncio.wait_for(first_run, 1)
        assert store.get(first["id"])["status"] == "cancelled"

        assert await asyncio.wait_for(runtime.process_pending_once(), 1)
        assert calls == [1, 2]
        assert store.get(second["id"])["status"] == "completed"
        await runtime.stop()

    asyncio.run(scenario())


def test_runtime_signal_does_not_stop_poller_or_other_job(tmp_path):
    async def scenario():
        store = JobStore(Path(tmp_path) / "jobs.sqlite3")
        service = OrganizerRuntimeService(FakeConfig(), store, FakeEngine())
        runtime = TelegramRuntime(service, FakeClient())
        await runtime.start()
        assert runtime.status()["running"] is True
        await runtime.stop()
        assert runtime.status()["running"] is False

    asyncio.run(scenario())


def test_shutdown_finishes_cancel_requested_during_child_drain(tmp_path):
    async def scenario():
        store = JobStore(Path(tmp_path) / "jobs.sqlite3")
        service = OrganizerRuntimeService(FakeConfig(), store, FakeEngine())
        child_started = asyncio.Event()
        child_finally_entered = threading.Event()
        release_child = threading.Event()
        cancel_result = []

        async def download(_client, _message, _node):
            child_started.set()
            try:
                await asyncio.Event().wait()
            finally:
                # Block the child while the worker drains it after shutdown.
                child_finally_entered.set()
                release_child.wait(5)

        runtime = TelegramRuntime(service, FakeClient(), legacy_download=download)
        payload = {"stage": "download", "message": {"chat_id": CHAT, "message_id": 3,
                   "media": [{"id": "3", "type": "video", "size": 7}]},
                   "media_message_ids": [3]}
        job = store.enqueue("telegram_message", "channel", payload,
                            source={"chat_id": CHAT, "message_id": 3},
                            snapshot={"chat_id": CHAT, "organizer": "plugin"},
                            plugin_id="plugin", plugin_version=1, dedupe_key="shutdown-cancel")

        def request_cancel_during_drain():
            if child_finally_entered.wait(5):
                cancel_result.append(store.cancel(job["id"]))
            release_child.set()

        cancel_thread = threading.Thread(target=request_cancel_during_drain, daemon=True)
        cancel_thread.start()
        status = await runtime.start()
        assert status["running"] is True
        await asyncio.wait_for(child_started.wait(), 1)
        assert store.get(job["id"])["status"] == "downloading"

        stopping = asyncio.create_task(runtime.stop())
        stopped_status = await asyncio.wait_for(stopping, 6)
        await asyncio.to_thread(cancel_thread.join, 1)

        assert not cancel_thread.is_alive()
        assert cancel_result and cancel_result[0]["status"] == "cancelling"
        assert store.get(job["id"])["status"] == "cancelled"
        assert stopped_status["running"] is False
        assert stopped_status["worker_alive"] is False
        assert stopped_status["poller_alive"] is False
    asyncio.run(scenario())


def test_cancel_winning_interrupted_update_race_is_finalized(tmp_path):
    async def scenario():
        store = JobStore(Path(tmp_path) / "jobs.sqlite3")
        service = OrganizerRuntimeService(FakeConfig(), store, FakeEngine())
        child_started = asyncio.Event()

        async def download(_client, _message, _node):
            child_started.set()
            await asyncio.Event().wait()

        original_update = service.update_job
        cancel_result = []

        def cancel_before_interrupted_update(job_id, **fields):
            if fields.get("status") == "interrupted":
                cancel_result.append(store.cancel(job_id))
            return original_update(job_id, **fields)

        service.update_job = cancel_before_interrupted_update
        runtime = TelegramRuntime(service, FakeClient(), legacy_download=download)
        payload = {"stage": "download", "message": {"chat_id": CHAT, "message_id": 4,
                   "media": [{"id": "4", "type": "video", "size": 7}]},
                   "media_message_ids": [4]}
        job = store.enqueue("telegram_message", "channel", payload,
                            source={"chat_id": CHAT, "message_id": 4},
                            snapshot={"chat_id": CHAT, "organizer": "plugin"},
                            plugin_id="plugin", plugin_version=1, dedupe_key="shutdown-cancel-race")

        await runtime.start()
        await asyncio.wait_for(child_started.wait(), 1)
        await asyncio.wait_for(runtime.stop(), 2)

        assert cancel_result and cancel_result[0]["status"] == "cancelling"
        assert store.get(job["id"])["status"] == "cancelled"
        assert runtime.status()["worker_alive"] is False
        assert runtime.status()["poller_alive"] is False

    asyncio.run(scenario())
