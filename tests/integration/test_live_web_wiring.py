"""Live wiring with disposable stores and Flask clients; no sockets/Telegram."""
import ast
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

try:
    from flask import Flask
except ImportError:
    Flask = None
from organizer_control.runtime import TelegramRuntime
from organizer_control.service import ManagementService
from test_legacy_hooks import ROOT, load_functions


def web_functions(*names, namespace):
    tree = ast.parse((ROOT / "module/web.py").read_text(encoding="utf-8"))
    body = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name in names]
    module = ast.Module(body=[ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0)] + body, type_ignores=[])
    target = dict(namespace)
    exec(compile(ast.fix_missing_locations(module), "module/web.py", "exec"), target)
    return target


@unittest.skipIf(Flask is None, "Flask dependencies are exercised in the disposable network-none image")
class LiveWebWiringTests(unittest.TestCase):
    def test_opt_in_builder_shares_management_stores_and_mounts_secure_ui(self):
        with tempfile.TemporaryDirectory() as root:
            config = Path(root) / "config.yaml"
            config.write_text("chat: []\n", encoding="utf-8")
            legacy_download, legacy_process = Mock(), Mock()
            state = load_functions("_build_organizer_runtime", "_organizer_runtime_enabled", namespace={
                "os": os, "app": SimpleNamespace(config_file=str(config)), "TelegramRuntime": TelegramRuntime,
                "_organizer_legacy_download": legacy_download, "_organizer_legacy_process": legacy_process})
            with patch.dict(os.environ, {"TDL_ORGANIZER_RUNTIME": "1", "TDL_ORGANIZER_STATE_DIR": str(Path(root) / "state")}):
                runtime = state["_build_organizer_runtime"](None)
            self.assertIsInstance(runtime.service, ManagementService)
            self.assertIs(runtime.service.runtime, runtime)
            self.assertIs(runtime._job_store(), runtime.service.jobs)
            self.assertIs(runtime.legacy_process, legacy_process)
            legacy = Flask("disposable-legacy")
            legacy.secret_key = "tdl"
            legacy.add_url_rule("/", "legacy_root", lambda: "legacy fixture")
            legacy.add_url_rule("/get_download_status", "legacy_speed", lambda: "legacy speed")
            web = web_functions("create_live_web_app", namespace={"_flask_app": legacy})
            self.assertIn("create_live_web_app", web)
            live = web["create_live_web_app"](runtime, legacy_app=legacy)
            self.assertIs(live.extensions["organizer_service"], runtime.service)
            self.assertNotEqual("tdl", live.secret_key)
            self.assertNotEqual(legacy.config["SESSION_COOKIE_NAME"], live.config["SESSION_COOKIE_NAME"])
            client = live.test_client()
            self.assertEqual(200, client.get("/").status_code)
            self.assertEqual(200, client.get("/api/organizer/status").status_code)
            self.assertEqual(401, client.get("/api/organizer/channels").status_code)
            self.assertEqual(b"legacy fixture", client.get("/legacy/").data)
            self.assertEqual(b"legacy speed", client.get("/get_download_status").data)

    def test_old_init_web_signature_keeps_legacy_app_without_enabling_new_ui(self):
        legacy = Flask("default-legacy")
        legacy.add_url_rule("/", "index", lambda: "original root")
        thread = Mock()
        web = web_functions("init_web", "get_flask_app", namespace={"_flask_app": legacy, "_active_flask_app": None,
                            "_organizer_runtime": None, "threading": SimpleNamespace(Thread=thread), "run_web_server": Mock()})
        web["init_web"](SimpleNamespace(web_login_secret="", debug_web=False, web_host="127.0.0.1", web_port=0))
        self.assertIs(legacy, web["get_flask_app"]())
        self.assertEqual(404, legacy.test_client().get("/api/organizer/status").status_code)
        thread.return_value.start.assert_called_once()


if __name__ == "__main__":
    unittest.main()
