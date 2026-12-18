import atexit
import contextlib
import io
import os
import sys
import tempfile
from types import SimpleNamespace
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
_SANDBOX = tempfile.TemporaryDirectory()
atexit.register(_SANDBOX.cleanup)

_ORIGINAL_CWD = Path.cwd()
_ENV_KEYS = ("MODEL_ID", "ANTHROPIC_API_KEY", "ANTHROPIC_BASE_URL",
             "ANTHROPIC_AUTH_TOKEN", "AGENT_DATA_DIR",
             "AGENT_WORKSPACE_SOURCE")
_ORIGINAL_ENV = {key: os.environ.get(key) for key in _ENV_KEYS}
sys.path.insert(0, str(ROOT))
try:
    os.chdir(_SANDBOX.name)
    os.environ["AGENT_DATA_DIR"] = str(Path(_SANDBOX.name) / "data")
    os.environ["MODEL_ID"] = "test-model"
    os.environ["ANTHROPIC_API_KEY"] = "test-key"
    os.environ.pop("ANTHROPIC_BASE_URL", None)
    os.environ.pop("ANTHROPIC_AUTH_TOKEN", None)
    with mock.patch("dotenv.load_dotenv", return_value=True):
        import mcp_client as mcp
        import agent_runtime as runtime
        from agent_engine import AgentEngine
    import cron_scheduler as scheduler
    import team_agents.messaging as messaging
    import team_agents.worktrees as worktrees
    import workspace_tools
finally:
    os.chdir(_ORIGINAL_CWD)
    for key, value in _ORIGINAL_ENV.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value


class AgentComponentTests(unittest.TestCase):
    def setUp(self):
        mcp.mcp_clients.clear()

    def test_safe_path_accepts_workspace_file_and_rejects_escape(self):
        self.assertEqual(workspace_tools.safe_path("notes.txt"),
                         runtime.WORKDIR / "notes.txt")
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

    def test_text_only_engine_does_not_expose_tools(self):
        class FakeMessages:
            request = None

            def create(self, **kwargs):
                self.request = kwargs
                return SimpleNamespace(content=[
                    SimpleNamespace(type="text", text="Hello from the agent")])

        fake_messages = FakeMessages()
        engine = AgentEngine(
            model_client=SimpleNamespace(messages=fake_messages),
            model="test-model")
        messages = []
        events = []
        answer = engine.run_turn(
            messages, "Hello", lambda event_type, data: events.append(
                (event_type, data)))
        self.assertEqual(answer, "Hello from the agent")
        self.assertNotIn("tools", fake_messages.request)
        self.assertEqual(messages[0], {"role": "user", "content": "Hello"})
        self.assertEqual(events[0][0], "user.message")
        self.assertEqual(events[1][0], "assistant.message")

    def test_mcp_server_registry(self):
        with contextlib.redirect_stdout(io.StringIO()):
            mcp.connect_mcp("docs")
        self.assertIn("docs", mcp.mcp_clients)
        self.assertEqual(
            mcp.mcp_clients["docs"].call_tool(
                "search", {"query": "example"}),
            "[docs] Found 3 results for 'example'")


if __name__ == "__main__":
    unittest.main()
