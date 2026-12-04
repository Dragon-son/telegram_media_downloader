"""Public HTTP reaction refresh with real publication and SQLite readback."""
import copy
import http.cookiejar
import json
import threading
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace
import xml.etree.ElementTree as ET

import pytest
from werkzeug.serving import make_server

from module.organizer_web import create_app
from organizer import OrganizerEngine
from organizer_control import ConfigStore, JobStore
from organizer_control.service import ManagementService


CHAT_ID = -1001234567890
MESSAGE_ID = 42
INITIAL_COUNTS = [{"emoji": "👍", "count": 4}]
REFRESHED_COUNTS = [{"emoji": "❤️", "count": 9}, {"emoji": "🎉", "count": 2}]
INITIAL_CHECKED_AT = "2026-12-02T05:00:00+00:00"
REFRESHED_CHECKED_AT = "2026-12-02T05:02:00+00:00"
MODES = ("integer", "string_chat", "string_message", "both_strings")
SYNTHETIC_MEDIA = {"101": b"synthetic-video-bytes", "102": b"synthetic-poster-bytes"}
RULE = """
def parse(message, options):
    return {"metadata": {"title": "Source ID fixture", "author": "Fixture", "plot": "Synthetic"}}

def plan(message, parsed, options):
    return {"items": [{
        "key": "source-id-work", "directory": "Synthetic/work",
        "files": [
            {"path": "fixture.mp4", "media_id": "101", "role": "video"},
            {"path": "poster.jpg", "media_id": "102", "role": "poster"},
            {"path": "description.txt", "text": "synthetic metadata", "role": "text"},
            {"path": "fixture.nfo", "text": '<movie><title>Source ID fixture</title><rating>4.5</rating><customrating>PG</customrating><plot>Synthetic</plot></movie>', "role": "nfo"},
        ],
    }]}
"""


class ArchiveHTTP:
    def __init__(self, root, mode, grouped):
        assert mode in MODES
        self.root = root
        self.calls = []
        self.before_reply = None
        self.server = self.thread = None
        self.database = root / "jobs.sqlite3"
        config_path = root / "fixture.yaml"
        config_path.write_text("web_login_secret: source-id-synthetic-only\nchat: []\n", encoding="utf-8")
        self.config = ConfigStore(config_path)
        self.jobs = JobStore(self.database, recover=False)
        self.engine = OrganizerEngine(root / "engine-state")
        # A packaged optional default may already own this ID. Never disable
        # seeding or expose its code; replace only this disposable saved rule.
        if any(plugin["id"] == "emby" for plugin in self.engine.plugins.list()):
            current = self.engine.plugins.get("emby")
            saved = self.engine.plugins.update("emby", RULE, expected_version=current["version"])
            assert saved["version"] == current["version"] + 1
        else:
            saved = self.engine.plugins.create("emby", "Synthetic fixture", "fixture.py", RULE)
        self.plugin_version = saved["version"]
        self.source = {
            "chat_id": str(CHAT_ID) if mode in ("string_chat", "both_strings") else CHAT_ID,
            "message_id": str(MESSAGE_ID) if mode in ("string_message", "both_strings") else MESSAGE_ID,
            "chat_title": "Synthetic source", "caption": "Source ID fixture", "media": [],
            "reaction_counts": copy.deepcopy(INITIAL_COUNTS),
            "reaction_counts_checked_at": INITIAL_CHECKED_AT,
        }
        if grouped:
            self.source["media_group_id"] = "source-id-synthetic-group"
        paths = {}
        for media_id, payload in SYNTHETIC_MEDIA.items():
            path = root / (media_id + (".mp4" if media_id == "101" else ".jpg"))
            path.write_bytes(payload)
            paths[media_id] = str(path)
            self.source["media"].append({"id": media_id, "type": "video" if media_id == "101" else "photo",
                                         "file_name": path.name, "size": len(payload)})
        self.output = root / "archive"
        result = self.engine.organize("emby", self.source, paths, self.output,
                                       {"plugin_version": self.plugin_version})
        self.initial_files = copy.deepcopy(result["items"][0]["files"])
        for file in result["items"][0]["files"]:
            if file.get("media_id") in SYNTHETIC_MEDIA:
                assert Path(file["path"]).read_bytes() == SYNTHETIC_MEDIA[file["media_id"]]
        queued = self.jobs.enqueue("organize", source={key: self.source[key] for key in
                                                      ("chat_id", "message_id", "chat_title")},
                                   snapshot={"output_dir": str(self.output)},
                                   plugin_id="emby", plugin_version=self.plugin_version)
        self.job_id = queued["id"]
        self.jobs.update(self.job_id, status="completed", result=result)
        self.reply = {"chat_id": CHAT_ID, "message_id": MESSAGE_ID, "chat_title": "Synthetic updated",
                      "reaction_counts": copy.deepcopy(REFRESHED_COUNTS),
                      "reaction_counts_checked_at": REFRESHED_CHECKED_AT}
        runtime = SimpleNamespace(refresh_archive_reactions=self.refresh)
        self.service = ManagementService(self.config, self.engine, self.jobs, runtime=runtime,
                                         state_dir=root / "control-state")

    def refresh(self, job_id, index):
        self.calls.append((job_id, index))
        assert (job_id, index) == (self.job_id, 0)
        if self.before_reply:
            self.before_reply()
        return copy.deepcopy(self.reply)

    def start(self):
        self.server = make_server("127.0.0.1", 0, create_app(self.service))
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = "http://127.0.0.1:" + str(self.server.server_port) + "/api/organizer"
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}),
                                                 urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        assert self.request("/archives")[0] == 401
        status, body = self.request("/status")
        assert status == 200 and body["authenticated"] is False
        status, body = self.request("/auth/login", "POST", {"password": "source-id-synthetic-only"},
                                    csrf=body["csrf_token"])
        assert status == 200 and body["authenticated"] is True
        self.csrf = body["csrf_token"]
        self.archive = self.listing()["archives"][0]
        assert self.archive["plugin_id"] == "emby"
        assert self.archive["plugin_version"] == self.plugin_version
        assert self.archive["deletable"] is True
        assert self.archive["plugin_actions_supported"] is True

    def close(self):
        if self.server is not None:
            assert self.thread is not None
            self.server.shutdown()
            self.thread.join(5)
            self.server.server_close()
            assert not self.thread.is_alive()

    def request(self, path, method="GET", body=None, csrf=None):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {"Content-Type": "application/json"}
        if csrf is not None:
            headers["X-CSRF-Token"] = csrf
        request = urllib.request.Request(self.base + path, data=data, method=method, headers=headers)
        try:
            with self.opener.open(request, timeout=10) as response:
                return response.status, json.load(response)
        except urllib.error.HTTPError as error:
            return error.code, json.load(error)

    def listing(self):
        status, body = self.request("/archives")
        assert status == 200, body
        assert body["total"] == 1
        assert len(body["archives"]) == 1
        return body

    def action(self):
        return self.request("/archive-items/" + self.archive["archive_id"] + "/actions/refresh_reactions",
                            "POST", {}, csrf=self.csrf)

    def persisted_source(self):
        return JobStore(self.database, recover=False).get(self.job_id)["result"]["source"]

    def replace_source_field(self, field, value):
        result = self.jobs.get(self.job_id)["result"]
        result["source"][field] = value
        self.jobs.update(self.job_id, result=result)


@pytest.fixture
def archive_http(tmp_path):
    worlds = []

    def create(mode="both_strings", grouped=False):
        root = tmp_path / str(len(worlds))
        root.mkdir()
        world = ArchiveHTTP(root, mode, grouped)
        worlds.append(world)
        world.start()
        return world

    yield create
    for world in reversed(worlds):
        world.close()


@pytest.mark.parametrize("mode", MODES)
def test_refresh_reactions_public_http_preserves_source_id_representation(archive_http, mode, record_property):
    world = archive_http(mode)
    before = world.persisted_source()
    nfo_file = next(file for file in world.initial_files if file.get("role") == "nfo")
    nfo_path = Path(nfo_file["path"])
    nfo_before = nfo_path.read_bytes()
    assert ET.fromstring(nfo_before).findtext("customrating") == "PG"
    media_before = {file["media_id"]: Path(file["path"]).read_bytes()
                    for file in world.initial_files if file.get("media_id") in SYNTHETIC_MEDIA}
    assert media_before == SYNTHETIC_MEDIA
    action_status, body = world.action()
    # Complete the same authenticated GET -> POST -> GET cycle even in the red
    # gate: a 503 must not hide a successful durable update from this regression.
    reread = world.listing()["archives"][0]
    persisted = world.persisted_source()
    nfo_after = nfo_path.read_bytes()
    nfo_root = ET.fromstring(nfo_after)
    media_after = {file["media_id"]: Path(file["path"]).read_bytes()
                   for file in world.initial_files if file.get("media_id") in SYNTHETIC_MEDIA}
    assert world.calls == [(world.job_id, 0)]
    assert persisted["reaction_counts"] == REFRESHED_COUNTS
    assert persisted["reaction_counts_checked_at"] == REFRESHED_CHECKED_AT
    assert reread["reaction_counts"] == REFRESHED_COUNTS
    assert reread["reaction_counts_checked_at"] == REFRESHED_CHECKED_AT
    assert nfo_after != nfo_before
    assert nfo_root.tag == "movie"
    assert nfo_root.findtext("rating") == "1.1"
    assert nfo_root.findtext("customrating") == "PG"
    assert nfo_root.findtext("title") == "Source ID fixture"
    assert media_after == media_before
    for field in ("chat_id", "message_id"):
        assert persisted[field] == before[field] == world.source[field]
        assert type(persisted[field]) is type(before[field]) is type(world.source[field])
        record_property("before_" + field + "_type", type(before[field]).__name__)
        record_property("persisted_" + field + "_type", type(persisted[field]).__name__)
    assert reread["archive_id"] == world.archive["archive_id"]
    assert reread["deletion_revision"] != world.archive["deletion_revision"]
    record_property("representation", mode)
    record_property("action_status", action_status)
    record_property("callback_calls", len(world.calls))
    record_property("archive_id_stable", True)
    record_property("deletion_revision_changed", True)
    assert action_status == 200, body
    assert body["archive"]["archive_id"] == world.archive["archive_id"]
    assert body["archive"]["deletion_revision"] == reread["deletion_revision"]
    assert body["reaction_counts"] == REFRESHED_COUNTS
    assert body["reaction_counts_checked_at"] == REFRESHED_CHECKED_AT


@pytest.mark.parametrize("field", ("chat_id", "message_id"))
def test_source_change_during_public_http_refresh_returns_409_without_counts_write(archive_http, field):
    world = archive_http(grouped=True)
    changed = "-1009999999999" if field == "chat_id" else "99"
    world.before_reply = lambda: world.replace_source_field(field, changed)
    status, body = world.action()
    assert status == 409, body
    assert world.calls == [(world.job_id, 0)]
    saved = world.persisted_source()
    assert saved[field] == changed and type(saved[field]) is str
    assert saved["reaction_counts"] == INITIAL_COUNTS
    assert saved["reaction_counts_checked_at"] == INITIAL_CHECKED_AT


@pytest.mark.parametrize("field", ("chat_id", "message_id"))
def test_mismatched_telegram_identity_returns_503_without_counts_write(archive_http, field):
    world = archive_http()
    before = world.persisted_source()
    world.reply[field] = -1009999999999 if field == "chat_id" else 99
    status, body = world.action()
    assert status == 503, body
    assert world.calls == [(world.job_id, 0)]
    assert world.persisted_source() == before
    reread = world.listing()["archives"][0]
    assert reread["reaction_counts"] == INITIAL_COUNTS
    assert reread["reaction_counts_checked_at"] == INITIAL_CHECKED_AT
    assert reread["archive_id"] == world.archive["archive_id"]
    assert reread["deletion_revision"] == world.archive["deletion_revision"]


@pytest.mark.parametrize("invalid", [True, 42.0, "not-numeric", None, {}, ["42"], "", "42.0", "+42", 0, -42],
                         ids=["bool", "float", "nonnumeric", "null", "object", "array", "empty", "fraction-string",
                              "plus-string", "zero", "negative"])
def test_malformed_message_source_is_rejected_before_telegram_or_counts_write(archive_http, invalid):
    # Group ownership remains genuine and stable while the message field is
    # malformed, so the source validator itself remains reachable over HTTP.
    world = archive_http(grouped=True)
    world.replace_source_field("message_id", invalid)
    before = world.persisted_source()
    status, body = world.action()
    assert status == 503, body
    assert world.calls == []
    assert world.persisted_source() == before
    assert before["reaction_counts"] == INITIAL_COUNTS
    assert before["reaction_counts_checked_at"] == INITIAL_CHECKED_AT


@pytest.mark.parametrize("field, invalid", [("chat_id", True), ("chat_id", float(CHAT_ID)),
                                           ("message_id", True), ("message_id", 42.0),
                                           ("message_id", "not-numeric")],
                         ids=["chat-bool", "chat-float", "message-bool", "message-float", "message-nonnumeric"])
def test_malformed_persisted_readback_is_not_accepted_as_verified_identity(archive_http, field, invalid):
    world = archive_http("integer")
    real_update = world.jobs.update_archive_reactions

    def persist_then_corrupt(*args, **kwargs):
        # Fault injection is local to this store instance, after its real SQL
        # commit. The API must inspect a fresh durable read, not this return value.
        saved = real_update(*args, **kwargs)
        world.replace_source_field(field, invalid)
        return saved

    world.jobs.update_archive_reactions = persist_then_corrupt
    status, body = world.action()
    assert status == 503, body
    assert world.calls == [(world.job_id, 0)]
    saved = world.persisted_source()
    assert type(saved[field]) is type(invalid)
    assert saved[field] == invalid
    assert saved["reaction_counts"] == REFRESHED_COUNTS
    assert saved["reaction_counts_checked_at"] == REFRESHED_CHECKED_AT
