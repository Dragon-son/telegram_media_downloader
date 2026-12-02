"""Durable individual-job cancellation regressions."""
from pathlib import Path
from types import SimpleNamespace

import pytest

from organizer_control.errors import ConflictError
from organizer_control.jobs import JobStore
from organizer_control.queue_groups import group_downloads, group_jobs
from organizer_control.config import ConfigStore
from organizer_control.service import ManagementService
from module.organizer_web import create_app


def make_store(tmp_path):
    return JobStore(Path(tmp_path) / "jobs.sqlite3")


def test_http_cancel_requires_auth_and_csrf_and_uses_stable_id(tmp_path):
    config = ConfigStore(Path(tmp_path) / "config.yaml", state_dir=tmp_path)
    store = make_store(tmp_path)
    service = ManagementService(config, jobs=store, state_dir=tmp_path)
    client = create_app(service).test_client()
    job = store.enqueue("backfill", dedupe_key="http-cancel")

    csrf = client.get("/api/organizer/status").get_json()["csrf_token"]
    assert client.post("/api/organizer/jobs/{}/cancel".format(job["id"]), json={}).status_code == 401
    setup_token = (Path(tmp_path) / "bootstrap.token").read_text().strip()
    login = client.post("/api/organizer/auth/setup", json={"setup_token": setup_token, "password": "cancel-test-password"},
                        headers={"X-CSRF-Token": csrf})
    assert login.status_code == 200, login.get_json()
    csrf = login.get_json()["csrf_token"]
    rejected = client.post("/api/organizer/jobs/{}/cancel".format(job["id"]), json={})
    assert rejected.status_code == 403
    response = client.post("/api/organizer/jobs/{}/cancel".format(job["id"]), json={},
                           headers={"X-CSRF-Token": csrf})
    assert response.status_code == 202
    assert response.get_json()["job"]["id"] == job["id"]
    assert store.get(job["id"])["status"] == "cancelled"


def test_queued_cancel_is_terminal_and_never_claimed(tmp_path):
    store = make_store(tmp_path)
    job = store.enqueue("backfill", payload={"spec": {"start_id": 1, "end_id": 2}})

    cancelled = store.cancel(job["id"])

    assert cancelled["status"] == "cancelled"
    assert store.claim() is None
    assert store.cancel(job["id"])["status"] == "cancelled"


def test_active_cancel_is_durable_and_stale_updates_cannot_resurrect(tmp_path):
    store = make_store(tmp_path)
    job = store.enqueue("telegram_message", payload={"stage": "download"})
    store.update(job["id"], status="downloading", step="download", progress=20)

    requested = store.cancel(job["id"])
    assert requested["status"] == "cancelling"
    assert store.update(job["id"], status="completed", step="completed")["status"] == "cancelling"
    assert store.finish_cancel(job["id"])["status"] == "cancelled"
    assert store.update(job["id"], status="completed")["status"] == "cancelled"


def test_cancel_rejects_organizing_and_ordinary_terminal_jobs(tmp_path):
    store = make_store(tmp_path)
    organizing = store.enqueue("telegram_message")
    store.update(organizing["id"], status="organizing", step="publish")
    with pytest.raises(ConflictError):
        store.cancel(organizing["id"])

    for status in ("completed", "skipped", "failed", "interrupted"):
        job = store.enqueue("telegram_message", dedupe_key="cancel-test-" + status)
        store.update(job["id"], status=status, step=status)
        with pytest.raises(ConflictError):
            store.cancel(job["id"])


def test_restart_recovers_cancelling_as_cancelled(tmp_path):
    store = make_store(tmp_path)
    job = store.enqueue("telegram_message")
    store.update(job["id"], status="downloading", step="download")
    store.cancel(job["id"])

    reopened = JobStore(store.path)
    assert reopened.get(job["id"])["status"] == "cancelled"


def test_group_projection_has_real_cancel_ids_without_jobs_payload():
    queued = {
        "id": "queued-child", "kind": "telegram_message", "status": "queued",
        "step": "waiting_connection", "progress": 0, "channel_id": "c",
        "source": {"chat_id": -100, "message_id": 4}, "payload": {
            "stage": "download", "message": {"chat_id": -100, "message_id": 4,
            "media": [{"id": "4", "file_name": "x.mp4", "size": 10}]},
            "media_message_ids": [4]}, "snapshot": {}, "created_at": "1", "updated_at": "1",
    }
    cancelling = {**queued, "id": "cancelling-child", "status": "cancelling", "updated_at": "2"}
    failed = {**queued, "id": "failed-child", "status": "failed", "updated_at": "3", "error": "old"}

    group = group_jobs([failed, cancelling, queued])[0]
    assert group["status"] == "failed"
    assert group["cancellable_job_ids"] == ["queued-child"]
    assert group["cancelling_job_ids"] == ["cancelling-child"]
    assert "jobs" in group

    compact = group_downloads([], [failed, cancelling, queued])[0]
    assert compact["cancellable_job_ids"] == ["queued-child"]
    assert compact["cancelling_job_ids"] == ["cancelling-child"]
    assert "jobs" not in compact


def test_cancel_does_not_delete_paths_or_unrelated_transfer(tmp_path, monkeypatch):
    from types import ModuleType
    import sys
    from organizer_control.runtime import TelegramRuntime

    data = {-100: {4: {"down_byte": 1}, 5: {"down_byte": 2}}}
    progress = ModuleType("module.download_stat")
    progress.get_download_result = lambda: data
    monkeypatch.setitem(sys.modules, "module.download_stat", progress)
    store = make_store(tmp_path)
    keep = tmp_path / "keep.part"
    keep.write_bytes(b"keep")
    job = store.enqueue("telegram_message", source={"chat_id": -100, "message_id": 4}, payload={
        "stage": "download", "message": {"chat_id": -100, "message_id": 4,
        "media": [{"id": "4", "file_name": "x.mp4", "size": 10}]},
        "media_message_ids": [4], "downloaded_media_paths": {"4": str(keep)},
    }, dedupe_key="path-cancel")
    store.update(job["id"], status="downloading", step="download")
    store.cancel(job["id"])
    runtime = TelegramRuntime(SimpleNamespace(), None)
    runtime._cleanup_transfer(store.get(job["id"]))
    assert keep.read_bytes() == b"keep"
    assert data == {-100: {5: {"down_byte": 2}}}


if __name__ == "__main__":
    pytest.main([__file__])
