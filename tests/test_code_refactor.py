import atexit
import contextlib
import importlib.util
import io
import os
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
_SANDBOX = tempfile.TemporaryDirectory()
atexit.register(_SANDBOX.cleanup)

_MODULE_NAME = "netanalysis_code_under_test"
_ORIGINAL_CWD = Path.cwd()
_ENV_KEYS = ("MODEL_ID", "ANTHROPIC_API_KEY", "ANTHROPIC_BASE_URL",
             "ANTHROPIC_AUTH_TOKEN")
_ORIGINAL_ENV = {key: os.environ.get(key) for key in _ENV_KEYS}
sys.path.insert(0, str(ROOT))
try:
    os.chdir(_SANDBOX.name)
    os.environ["MODEL_ID"] = "test-model"
    os.environ["ANTHROPIC_API_KEY"] = "test-key"
    os.environ.pop("ANTHROPIC_BASE_URL", None)
    os.environ.pop("ANTHROPIC_AUTH_TOKEN", None)
    spec = importlib.util.spec_from_file_location(_MODULE_NAME, ROOT / "code.py")
    if spec is None or spec.loader is None:
        raise ImportError("Could not load code.py for regression tests")
    CODE = importlib.util.module_from_spec(spec)
    sys.modules[_MODULE_NAME] = CODE
    with mock.patch("dotenv.load_dotenv", return_value=True):
        spec.loader.exec_module(CODE)
    import scheduler
    import team_agents.messaging as messaging
    import worktrees
    import workspace_tools
finally:
    os.chdir(_ORIGINAL_CWD)
    for key, value in _ORIGINAL_ENV.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value


class CodeBehaviorTests(unittest.TestCase):
    def setUp(self):
        CODE.mcp_clients.clear()

    def test_safe_path_accepts_workspace_file_and_rejects_escape(self):
        self.assertEqual(workspace_tools.safe_path("notes.txt"),
                         CODE.WORKDIR / "notes.txt")
        with self.assertRaises(ValueError):
            workspace_tools.safe_path("../outside.txt")

    def test_todo_normalization_accepts_lists_and_rejects_invalid_entries(self):
        todos = [{"content": "write tests", "status": "pending"}]
        normalized, error = workspace_tools._normalize_todos(todos)
        self.assertEqual(normalized, todos)
        self.assertIsNone(error)

        normalized, error = workspace_tools._normalize_todos(
            '[{"content": "write tests", "status": "pending"}]')
        self.assertEqual(normalized, todos)
        self.assertIsNone(error)

        normalized, error = workspace_tools._normalize_todos(
            [{"content": "bad status", "status": "unknown"}])
        self.assertIsNone(normalized)
        self.assertIn("invalid status", error)

    def test_worktree_name_validation(self):
        self.assertIsNone(worktrees.validate_worktree_name("feature-1"))
        self.assertIsNotNone(worktrees.validate_worktree_name(".."))
        self.assertIsNotNone(worktrees.validate_worktree_name("bad name"))

    def test_cron_validation_and_matching(self):
        self.assertIsNone(scheduler.validate_cron("*/5 * * * *"))
        self.assertIn("out of bounds", scheduler.validate_cron("61 * * * *"))
        self.assertTrue(scheduler.cron_matches(
            "0 9 * * 1", datetime(2026, 1, 5, 9, 0)))
        self.assertFalse(scheduler.cron_matches(
            "0 9 * * 1", datetime(2026, 1, 5, 9, 1)))

    def test_message_bus_round_trip_consumes_inbox(self):
        bus = messaging.MessageBus()
        with contextlib.redirect_stdout(io.StringIO()):
            bus.send("agent-a", "agent-b", "hello")
        self.assertEqual(bus.read_inbox("agent-b")[0]["content"], "hello")
        self.assertEqual(bus.read_inbox("agent-b"), [])

    def test_builtin_tool_definitions_have_matching_handlers(self):
        names = [tool["name"] for tool in CODE.BUILTIN_TOOLS]
        self.assertEqual(len(names), len(set(names)))
        self.assertIn("compact", names)
        self.assertEqual(set(names) - {"compact"}, set(CODE.BUILTIN_HANDLERS))

    def test_mcp_tools_are_added_to_tool_pool(self):
        with contextlib.redirect_stdout(io.StringIO()):
            CODE.connect_mcp("docs")
        tools, handlers = CODE.assemble_tool_pool()
        self.assertIn("mcp__docs__search", {tool["name"] for tool in tools})
        self.assertEqual(
            handlers["mcp__docs__search"](query="example"),
            "[docs] Found 3 results for 'example'")


if __name__ == "__main__":
    unittest.main()
