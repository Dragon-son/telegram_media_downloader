"""Real loopback HTTP -> offline management -> shared SQLite source binding."""
import asyncio
import http.cookiejar
import json
import secrets
import threading
import urllib.error
import urllib.request

import pytest
from werkzeug.serving import make_server

from module.organizer_web import create_app
from organizer import OrganizerEngine
from organizer_control.jobs import JobStore
from organizer_control.runtime import TelegramRuntime
from organizer_control.service import ManagementService
import test_runtime_username_binding as binding_fixtures
import test_telegram_runtime as fixtures


async def scenario(reference, mode):
    fixture = binding_fixtures.UsernameBindingTests()
    await fixture.asyncSetUp()
    server = None
    thread = None
    try:
        numeric = isinstance(reference, int)
        if not numeric:
            fixture.reference(reference)
        else:
            fixture.resolve_calls = []
            async def forbidden(*args):
                raise AssertionError("numeric source must not resolve get_chat")
            fixture.client.get_chat = forbidden
        config_before = fixture.config_path.read_bytes()
        service = ManagementService(fixture.config, OrganizerEngine(fixture.root / "engine"),
                                    fixture.jobs, state_dir=fixture.root / "state")
        runtime = TelegramRuntime(service, fixture.client, legacy_download=fixture.legacy_download)
        if mode != "unknown" and not numeric:
            resolved = await runtime._resolve_channel(fixture.config.channels()[0])
            assert resolved["chat_id"] == fixtures.CHAT_ID
        # A separate store proves that HTTP does not depend on runtime memory.
        service.jobs = JobStore(fixture.jobs.path, recover=False)
        assert service.runtime is None
        server = make_server("127.0.0.1", 0, create_app(service), threaded=True)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = "http://127.0.0.1:" + str(server.server_port) + "/api/organizer"
        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        csrf = None

        def request(path, body=None, expected=200, with_csrf=True):
            headers = {"Accept": "application/json"}
            if csrf and with_csrf:
                headers["X-CSRF-Token"] = csrf
            data = None if body is None else json.dumps(body).encode()
            if data is not None:
                headers["Content-Type"] = "application/json"
            try:
                response = opener.open(urllib.request.Request(base + path, data=data, headers=headers), timeout=5)
            except urllib.error.HTTPError as exc:
                response = exc
            with response:
                assert response.status == expected
                return json.load(response)

        csrf = request("/status")["csrf_token"]
        endpoint = "/channels/" + fixture.channel["id"] + "/backfill"
        spec = {"start_id": 20, "end_id": 20}
        request(endpoint, spec, expected=401)
        csrf = request("/auth/setup", {
            "setup_token": (service.state_dir / "bootstrap.token").read_text().strip(),
            "password": secrets.token_urlsafe(32),
        })["csrf_token"]
        request(endpoint, spec, expected=403, with_csrf=False)
        assert service.jobs.stats()["total"] == 0
        job = request(endpoint, spec, expected=202)["job"]
        queued = service.jobs.get(job["id"])
        assert queued["step"] == "waiting_connection"
        assert queued["payload"]["waiting_for_connection"] is True
        fetches = []

        async def get_messages(chat_id, message_ids):
            fetches.append((chat_id, message_ids))
            if mode == "retry" and len(fetches) == 1:
                raise TimeoutError("fixture scan failure")
            return []

        fixture.client.get_messages = get_messages
        if mode == "retry":
            await runtime.process_pending_once()
            assert service.jobs.get(job["id"])["status"] == "failed"
        service.jobs = JobStore(fixture.jobs.path, recover=False)
        if mode == "retry":
            request("/jobs/" + job["id"] + "/retry", {}, expected=202)
        if mode in ("changed", "retry"):
            fixture.resolved_id = binding_fixtures.OTHER
        restarted = TelegramRuntime(service, fixture.client, legacy_download=fixture.legacy_download)
        await restarted.process_pending_once()
        final = service.jobs.get(job["id"])
        if mode in ("changed", "retry"):
            assert final["status"] == "skipped", final
            assert final["result"]["reason"] == "source_changed"
            assert fetches == ([(fixtures.CHAT_ID, 20)] if mode == "retry" else [])
        else:
            assert final["status"] == "completed", final
            assert fetches == [(fixtures.CHAT_ID, 20)]
        if not numeric:
            binding = {"chat_id": fixtures.CHAT_ID, "source_reference": "@fixture_channel"}
            assert final["payload"]["source_binding"] == binding
            if mode != "unknown":
                assert queued["source"] == binding
                assert queued["snapshot"]["chat_id"] == fixtures.CHAT_ID
                assert queued["snapshot"]["source_reference"] == "@fixture_channel"
                assert queued["payload"]["channel"]["chat_id"] == fixtures.CHAT_ID
                assert queued["payload"]["channel"]["source_reference"] == "@fixture_channel"
                assert queued["payload"]["source_binding"] == binding
            else:
                assert queued["snapshot"]["chat_id"] == "@fixture_channel"
                assert not queued["payload"].get("source_binding")
                # First execution's binding survives another store reconstruction.
                assert JobStore(fixture.jobs.path, recover=False).get(job["id"])["payload"]["source_binding"] == binding
        else:
            assert fixture.resolve_calls == []
        assert fixture.download_calls == []
        if mode == "same":
            repeated = request(endpoint, spec, expected=202)["job"]
            other_range = request(endpoint, {"end_id": 21}, expected=202)["job"]
            assert len({job["id"], repeated["id"], other_range["id"]}) == 3
            assert service.jobs.get(other_range["id"])["payload"]["end_id"] == 21
        assert fixture.config_path.read_bytes() == config_before
    finally:
        if server is not None:
            server.shutdown()
            server.server_close()
        if thread is not None:
            thread.join(timeout=5)
        await fixture.asyncTearDown()


@pytest.mark.parametrize("reference", ["@fixture_channel", "https://t.me/fixture_channel"])
@pytest.mark.parametrize("mode", ["changed", "same", "unknown", "retry"])
def test_offline_http_reference_binding(reference, mode):
    asyncio.run(scenario(reference, mode))


def test_offline_http_numeric_never_resolves():
    asyncio.run(scenario(fixtures.CHAT_ID, "same"))
