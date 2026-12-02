"""Program-only restart contracts; no production sessions or network calls."""
import asyncio
from contextlib import contextmanager
import importlib
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from module.organizer_web import create_app
from organizer_control.config import ConfigStore
from organizer_control.service import ManagementService
from test_legacy_hooks import load_functions


class RestartHTTPTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.config = ConfigStore(self.root / "config.yaml")
        self.config.update_settings({"api_id": 12345, "api_hash": "offline-fixture"})
        self.runner = SimpleNamespace(restart_requested=False)
        self.runtime = SimpleNamespace(legacy_app=self.runner,
            status=lambda: {"connected": False, "mode": "offline"})
        self.service = ManagementService(self.config, runtime=self.runtime, state_dir=self.root)
        self.app = create_app(self.service)
        self.client = self.app.test_client()
        self.csrf = self.status()["csrf_token"]

    def status(self):
        return self.client.get("/api/organizer/status").get_json()

    def write(self, route="/restart", value=None, csrf=True, method="POST"):
        return self.client.open("/api/organizer" + route, method=method,
            json={} if value is None else value,
            headers={"X-CSRF-Token": self.csrf} if csrf else {})

    def login(self):
        token = (self.root / "bootstrap.token").read_text().strip()
        response = self.write("/auth/setup", {"setup_token": token,
            "password": "isolated-restart-test-password"})
        self.assertEqual(200, response.status_code)
        self.csrf = self.status()["csrf_token"]

    def test_restart_requires_authentication_and_does_not_set_flag(self):
        self.assertEqual(401, self.write().status_code)
        self.assertFalse(self.runner.restart_requested)

    def test_restart_requires_csrf_and_json(self):
        self.login()
        self.assertEqual(403, self.write(csrf=False).status_code)
        response = self.client.post("/api/organizer/restart", data="{}",
            content_type="text/plain", headers={"X-CSRF-Token": self.csrf})
        self.assertEqual(415, response.status_code)
        self.assertFalse(self.runner.restart_requested)

    def test_restart_rejects_invalid_body(self):
        self.login()
        self.assertEqual(400, self.write(value=[]).status_code)
        self.assertFalse(self.runner.restart_requested)

    def test_authenticated_request_is_one_shot_and_reports_old_process(self):
        self.login()
        before = self.status()
        response = self.write()
        self.assertEqual(202, response.status_code)
        self.assertEqual({"restarting": True, "already_requested": False,
            "process_instance_id": before["process_instance_id"]}, response.get_json())
        self.assertTrue(self.runner.restart_requested)
        duplicate = self.write()
        self.assertEqual(202, duplicate.status_code)
        self.assertTrue(duplicate.get_json()["already_requested"])
        self.assertEqual(before["process_instance_id"], self.status()["process_instance_id"])
        self.assertTrue(self.status()["restarting"])

    def test_unsupported_offline_mode_does_not_claim_a_restart(self):
        self.login()
        for runtime in (None, SimpleNamespace(legacy_app=None),
                        SimpleNamespace(legacy_app=SimpleNamespace())):
            with self.subTest(runtime=runtime):
                self.service.runtime = runtime
                response = self.write()
                self.assertEqual(503, response.status_code)
                self.assertIn("不支持", response.get_json()["error"])
                self.assertFalse(self.status()["restarting"])

    def test_process_marker_changes_only_when_app_is_recreated(self):
        before = self.status()
        self.assertEqual(before["process_instance_id"], self.status()["process_instance_id"])
        next_app = create_app(self.service)
        after = next_app.test_client().get("/api/organizer/status").get_json()
        self.assertNotEqual(before["process_instance_id"], after["process_instance_id"])
        self.assertFalse(after["restarting"])
        self.assertNotIn("settings", after)
        self.assertNotIn("api_hash", after)

    def test_saved_settings_are_not_changed_by_restart_request(self):
        self.login()
        response = self.write("/settings", {"max_download_task": 7}, method="PUT")
        self.assertEqual(200, response.status_code)
        saved = self.config.path.read_bytes()
        self.assertEqual(202, self.write().status_code)
        self.assertEqual(saved, self.config.path.read_bytes())
        self.assertNotIn("restart_requested", self.config.read())


class RestartLifecycleTests(unittest.TestCase):
    def state(self, requested=False):
        app = SimpleNamespace(restart_requested=requested, restart_program=True)
        state = load_functions("_run_program", namespace={"app": app,
            "_check_config": Mock(return_value=True), "main": Mock(),
            "_restart_process": Mock()})
        return app, state

    def test_config_failure_neither_runs_nor_restarts(self):
        _, state = self.state(True)
        state["_check_config"].return_value = False
        state["_run_program"]()
        state["main"].assert_not_called()
        state["_restart_process"].assert_not_called()

    def test_normal_completion_and_legacy_option_do_not_restart(self):
        _, state = self.state(False)
        state["_run_program"]()
        state["main"].assert_called_once_with()
        state["_restart_process"].assert_not_called()

    def test_restart_waits_for_main_to_finish(self):
        app, state = self.state()
        order = []
        def main():
            app.restart_requested = True
            order.append("cleanup-and-persist")
        state["main"] = main
        state["_restart_process"].side_effect = lambda: order.append("exec")
        state["_run_program"]()
        self.assertEqual(["cleanup-and-persist", "exec"], order)

    def test_cleanup_error_is_not_reported_as_successful_restart(self):
        _, state = self.state(True)
        state["main"].side_effect = OSError("fixture save failed")
        with self.assertRaises(OSError):
            state["_run_program"]()
        state["_restart_process"].assert_not_called()

    def test_exec_preserves_interpreter_flags_launcher_and_arguments(self):
        fake_sys = SimpleNamespace(executable="/usr/local/bin/python", stdout=Mock(), stderr=Mock(),
            argv=["organizer_entrypoint.py", "--config", "/fixture/config.yaml"],
            orig_argv=["python", "-u", "organizer_entrypoint.py", "--config", "/fixture/config.yaml"])
        fake_os = SimpleNamespace(execv=Mock(), environ={"WERKZEUG_SERVER_FD": "9"},
                                  set_inheritable=Mock())
        state = load_functions("_restart_process", namespace={"sys": fake_sys, "os": fake_os,
            "logger": Mock()})
        state["_restart_process"]()
        fake_os.execv.assert_called_once_with("/usr/local/bin/python",
            ["/usr/local/bin/python", "-u", "organizer_entrypoint.py", "--config", "/fixture/config.yaml"])
        fake_sys.stdout.flush.assert_called_once()
        fake_sys.stderr.flush.assert_called_once()
        fake_os.set_inheritable.assert_called_once_with(9, False)
        self.assertNotIn("WERKZEUG_SERVER_FD", fake_os.environ)

    def test_exec_has_an_argv_fallback_and_does_not_hide_errors(self):
        fake_sys = SimpleNamespace(executable="python", argv=["media_downloader.py"],
            stdout=Mock(), stderr=Mock())
        fake_os = SimpleNamespace(execv=Mock(side_effect=OSError("fixture exec failed")), environ={})
        state = load_functions("_restart_process", namespace={"sys": fake_sys, "os": fake_os,
            "logger": Mock()})
        with self.assertRaises(OSError):
            state["_restart_process"]()
        fake_os.execv.assert_called_once_with("python", ["python", "media_downloader.py"])

    def test_live_launcher_releases_session_and_health_before_exec(self):
        module = importlib.import_module("organizer_entrypoint")
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            config = root / "config.yaml"
            config.write_text("chat: []\n")
            events = []
            @contextmanager
            def session_lock(*args, **kwargs):
                events.append("lock")
                try:
                    yield
                finally:
                    events.append("unlock")
            app = SimpleNamespace(restart_requested=True)
            base = type("OfflineClient", (), {})
            fake = SimpleNamespace(app=app, HookClient=base, _check_config=lambda: True,
                main=lambda: events.append("main-cleaned"),
                _restart_process=lambda: events.append("exec"))
            health = SimpleNamespace(start=lambda: events.append("health-start"),
                                     stop=lambda: events.append("health-stop"))
            args = module.parser().parse_args(["--config", str(config),
                "--sessions-dir", str(root / "sessions"), "--state-dir", str(root / "state")])
            with patch.dict(sys.modules, {"media_downloader": fake,
                    "organizer_control.telegram_login": SimpleNamespace(session_lock=session_lock)}), \
                 patch.object(module, "session_authorized", return_value=True), \
                 patch.object(module, "RuntimeHealth", return_value=health), \
                 patch.dict("os.environ"):
                self.assertEqual(0, module.run_live(args))
            self.assertEqual(["lock", "health-start", "main-cleaned", "health-stop", "unlock", "exec"], events)
            self.assertIs(base, fake.HookClient)

    def test_main_cancels_bootstrap_and_workers_before_client_close_and_save(self):
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self.addCleanup(loop.close)
        events = []
        async def blocked(name):
            try:
                await asyncio.Event().wait()
            finally:
                events.append(name + "-cancelled")
        async def record(name):
            events.append(name)
        app = SimpleNamespace(loop=loop, api_id=123, api_hash="fixture", proxy={},
            session_file_path="unused", start_timeout=1, max_concurrent_transmissions=1,
            max_download_task=2, bot_token="", pre_run=Mock(), is_running=True,
            update_config=lambda: events.append("persist"), total_download_task=0,
            cloud_drive_config=SimpleNamespace(total_upload_success_file_count=0))
        runtime = SimpleNamespace(start=lambda: record("runtime-start"),
                                  stop=lambda: record("runtime-stop"))
        state = load_functions("main", "_cancel_download_tasks", namespace={
            "app": app, "asyncio": asyncio, "HookClient": Mock(),
            "_build_organizer_runtime": lambda client: runtime, "init_web": Mock(),
            "set_max_concurrent_transmissions": Mock(), "start_server": lambda client: record("client-start"),
            "stop_server": lambda client: record("client-stop"), "logger": Mock(), "_t": lambda text: text,
            "download_all_chat": lambda client: blocked("bootstrap"),
            "worker": lambda client: blocked("worker"),
            "_exec_loop": lambda: loop.run_until_complete(asyncio.sleep(0))})
        state["main"]()
        self.assertEqual(2, events.count("worker-cancelled"))
        self.assertIn("bootstrap-cancelled", events)
        self.assertLess(events.index("runtime-stop"), events.index("bootstrap-cancelled"))
        self.assertLess(events.index("bootstrap-cancelled"), events.index("client-stop"))
        self.assertEqual(["client-stop", "persist"], events[-2:])
        self.assertEqual(set(), asyncio.all_tasks(loop))


class RestartAsyncTests(unittest.IsolatedAsyncioTestCase):
    async def test_cancellation_waits_for_cleanup(self):
        events = []
        async def pending():
            try:
                await asyncio.Event().wait()
            finally:
                await asyncio.sleep(0)
                events.append("cleaned")
        tasks = [asyncio.create_task(pending()) for _ in range(2)]
        await asyncio.sleep(0)
        state = load_functions("_cancel_download_tasks", namespace={"asyncio": asyncio})
        await state["_cancel_download_tasks"](tasks)
        self.assertEqual(["cleaned", "cleaned"], events)
        self.assertTrue(all(task.cancelled() for task in tasks))
        await state["_cancel_download_tasks"]([])

    async def test_one_shot_request_breaks_active_runtime_wait_loop(self):
        app = SimpleNamespace(chat_download_config={}, bot_token="", restart_program=False,
                              restart_requested=True)
        state = load_functions("run_until_all_task_finish", namespace={"app": app,
            "_organizer_runtime": SimpleNamespace(running=True), "asyncio": asyncio})
        await asyncio.wait_for(state["run_until_all_task_finish"](), timeout=1)
