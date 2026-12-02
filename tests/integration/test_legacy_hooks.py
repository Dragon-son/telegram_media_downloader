"""Exercise actual legacy hook function bodies without importing Telegram libs."""
import ast
import asyncio
import os
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

ROOT = Path(__file__).resolve().parents[2]


def load_functions(*names, namespace=None):
    tree = ast.parse((ROOT / "media_downloader.py").read_text(encoding="utf-8"))
    wanted = set(names)
    body = [node for node in tree.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name in wanted]
    compiled = ast.Module(body=[ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0)] + body,
                          type_ignores=[])
    target = dict(namespace or {})
    exec(compile(ast.fix_missing_locations(compiled), "media_downloader.py", "exec"), target)
    return target


class LegacyHookIntegrationTests(unittest.IsolatedAsyncioTestCase):
    def namespace(self, *, plugin="", runtime=None):
        node = SimpleNamespace(chat_id=123, download_status={}, total_task=0, client=None,
                                start_offset_id=0, end_offset_id=0, limit=0, is_running=False)
        message = SimpleNamespace(empty=False, id=5)
        queue = asyncio.Queue()
        config = SimpleNamespace(organizer_plugin=plugin, enabled=True)
        app = SimpleNamespace(chat_download_config={123: config})
        state = load_functions(
            "add_download_task", "_organizer_plugin_for", "download_chat_task", "_organizer_channel",
            namespace={"app": app, "queue": queue, "_organizer_runtime": runtime,
                       "DownloadStatus": SimpleNamespace(Downloading="downloading", SkipDownload="skip"),
                       "logger": Mock()},
        )
        return state, node, message, queue

    async def test_no_plugin_retains_original_queue_and_node_accounting(self):
        state, node, message, queue = self.namespace()
        self.assertTrue(await state["add_download_task"](message, node))
        self.assertEqual((message, node), await queue.get())
        self.assertEqual(1, node.total_task)
        self.assertEqual("downloading", node.download_status[5])

    async def test_plugin_routes_common_queue_boundary_through_runtime(self):
        runtime = SimpleNamespace(submit_message=AsyncMock(return_value={"id": "job"}),
                                  _find_channel=lambda cid: {"id": "ch", "chat_id": cid,
                                                             "enabled": True, "organizer": "emby"})
        state, node, message, queue = self.namespace(plugin="emby", runtime=runtime)
        self.assertTrue(await state["add_download_task"](message, node))
        runtime.submit_message.assert_awaited_once()
        self.assertEqual(0, queue.qsize())
        self.assertEqual(0, node.total_task)

    async def test_plugin_without_opt_in_is_fail_closed_not_downloaded_unfiltered(self):
        state, node, message, queue = self.namespace(plugin="emby")
        self.assertFalse(await state["add_download_task"](message, node))
        self.assertEqual(0, queue.qsize())

    async def test_plugin_startup_does_not_implicitly_backfill_history(self):
        runtime = SimpleNamespace(submit_message=AsyncMock(),
                                  _find_channel=lambda cid: {"id": "ch", "chat_id": cid,
                                                             "enabled": True, "organizer": "emby"})
        state, node, message, queue = self.namespace(plugin="emby", runtime=runtime)
        state["get_chat_history_v2"] = Mock(side_effect=AssertionError("unsafe history must not run"))
        config = SimpleNamespace(organizer_plugin="emby", enabled=True, ids_to_retry=[], need_check=False,
                                 total_task=0, last_read_message_id=0)
        await state["download_chat_task"](object(), config, node)
        state["get_chat_history_v2"].assert_not_called()
        self.assertTrue(config.need_check)

    async def test_live_runtime_disabled_by_default_and_explicit_opt_in(self):
        state = load_functions("_organizer_runtime_enabled", namespace={"os": os})
        with patch.dict(os.environ, {}, clear=True):
            self.assertFalse(state["_organizer_runtime_enabled"]())
        with patch.dict(os.environ, {"TDL_ORGANIZER_RUNTIME": "1"}, clear=True):
            self.assertTrue(state["_organizer_runtime_enabled"]())


if __name__ == "__main__":
    unittest.main()
