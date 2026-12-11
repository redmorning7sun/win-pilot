import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from src import server as entrypoint


class ServerTests(unittest.IsolatedAsyncioTestCase):
    async def test_exact_tool_names_and_compatible_parameter_schemas(self):
        tools = await entrypoint.server.list_tools()
        self.assertCountEqual([tool.name for tool in tools], [
            "list_windows", "launch_app", "manage_window", "inspect_ui", "read_text",
            "wait_text", "act_ui", "type_text", "send_hotkey", "run_sequence", "obsidian_notes",
        ])
        schemas = {tool.name: tool.input_schema for tool in tools}
        for name, required, defaults, new_param, param_type in (
            ("wait_text", [], {
                "handle": 0, "query": "", "baseline": None, "timeout": 12.0, "settle_seconds": 0.8,
                "poll_interval": 0.35, "tail": 40, "min_len": 1, "expect_sent": "",
            }, "expect_sent", "string"),
            ("type_text", ["text"], {
                "handle": 0, "query": "", "mode": "auto", "press_enter": False,
                "restore_focus": False, "paste_delay": 0.2,
            }, "paste_delay", "number"),
        ):
            with self.subTest(tool=name):
                schema = schemas[name]
                self.assertEqual(schema.get("required", []), required)
                properties = schema["properties"]
                self.assertCountEqual(properties, [*required, *defaults])
                self.assertEqual({key: properties[key]["default"] for key in defaults}, defaults)
                self.assertEqual(properties[new_param]["type"], param_type)

    def test_wrappers_forward_new_options(self):
        with patch.object(entrypoint.desktop.uia_worker, "wait_text", return_value={"settled": True}) as wait:
            self.assertEqual(entrypoint.wait_text(handle=20, expect_sent="prompt"), {"settled": True})
            wait.assert_called_once_with(
                handle=20, query="", baseline=None, timeout=12.0, settle_seconds=0.8,
                poll_interval=0.35, tail=40, min_len=1, expect_sent="prompt",
            )
        with patch.object(entrypoint.desktop, "type_text", return_value={"mode_used": "paste"}) as send:
            self.assertEqual(entrypoint.type_text("prompt", mode="paste", paste_delay=0.4), {"mode_used": "paste"})
            send.assert_called_once_with(
                text="prompt", handle=0, query="", mode="paste", press_enter=False,
                restore_focus=False, paste_delay=0.4,
            )

    async def test_obsidian_tool_round_trips_note_using_temporary_config(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        vault = root / "Vault"
        vault.mkdir()
        config_path = root / "obsidian.json"
        config_path.write_text(json.dumps({"vaults": {"test-id": {"path": str(vault)}}}), encoding="utf-8-sig")
        self.enterContext(patch.object(entrypoint.obsidian, "_obsidian_config_path", return_value=config_path))
        start_app = self.enterContext(patch.object(entrypoint.obsidian.os, "startfile"))

        args = {"vault": "test-id", "folder": "Notes", "title": "Example"}
        created = await entrypoint.server.call_tool(
            "obsidian_notes", {"action": "create", "content": "临时笔记", **args}
        )
        self.assertFalse(created.is_error)
        self.assertTrue(created.structured_content["written"])
        self.assertEqual(created.structured_content["relative_path"], "Notes/Example.md")
        read = await entrypoint.server.call_tool("obsidian_notes", {"action": "read", **args})
        self.assertFalse(read.is_error)
        self.assertEqual(read.structured_content["content"], "临时笔记")
        self.assertEqual((vault / "Notes" / "Example.md").read_text(encoding="utf-8"), "临时笔记")
        start_app.assert_not_called()

    def test_main_runs_stdio_transport(self):
        with (
            patch.object(entrypoint.server, "run") as run,
            patch.object(entrypoint.desktop.uia_worker, "shutdown") as shutdown,
        ):
            entrypoint.main()
        run.assert_called_once_with(transport="stdio")
        shutdown.assert_called_once_with()
