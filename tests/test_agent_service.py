import atexit
import asyncio
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
import httpx
from unittest import mock


_TEMP = tempfile.TemporaryDirectory()
atexit.register(_TEMP.cleanup)
_DATA_DIR = Path(_TEMP.name) / "data"
os.environ["AGENT_DATA_DIR"] = str(_DATA_DIR)
os.environ.pop("AGENT_WORKSPACE_SOURCE", None)
os.environ.setdefault("MODEL_ID", "test-model")
os.environ.setdefault("ANTHROPIC_API_KEY", "test-key")

from agent_service import AgentService
from api import create_app
from agent_engine import TurnCancelled
from cli import _service_url, _should_use_environment_proxy
from service_store import ServiceStore
from workspace_manager import ensure_user_workspace


class FakeEngine:
    def run_turn(self, messages, prompt, emit, cancel_event=None):
        messages.append({"role": "user", "content": prompt})
        emit("user.message", {"content": prompt})
        answer = f"answer: {prompt}"
        messages.append({"role": "assistant", "content": answer})
        emit("assistant.message", {"content": answer})
        return answer


class AgentServiceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        env_patch = mock.patch.dict(
            os.environ, {"AGENT_DATA_DIR": str(Path(self.temp.name) / "data")})
        env_patch.start()
        self.addCleanup(env_patch.stop)
        self.store = ServiceStore(Path(self.temp.name) / "service.sqlite3")
        with mock.patch("service_store.PASSWORD_ITERATIONS", 1000):
            self.alice = self.store.create_user("alice", "alice-test-password")
            self.bob = self.store.create_user("bob", "bob-test-password")
        self.service = AgentService(self.store, FakeEngine(), max_workers=2)
        self.addCleanup(self.service.close)

    def test_password_tokens_and_revocation(self):
        with mock.patch("service_store.PASSWORD_ITERATIONS", 1000):
            login = self.store.issue_token("alice", "alice-test-password")
        self.assertIsNotNone(login)
        token, user = login
        self.assertEqual(user.id, self.alice.id)
        self.assertIsNone(self.store.issue_token("alice", "wrong-password"))
        self.assertEqual(self.store.user_for_token(token), self.alice)
        self.store.revoke_token(token)
        self.assertIsNone(self.store.user_for_token(token))

    def test_users_get_distinct_sessions_and_cannot_access_each_others(self):
        alice_session = self.service.create_session(self.alice.id, "Alice")
        bob_session = self.service.create_session(self.bob.id, "Bob")
        self.assertEqual(
            [item["id"] for item in self.service.list_sessions(self.alice.id)],
            [alice_session["id"]])
        self.assertIsNone(self.store.load_session(
            self.bob.id, alice_session["id"]))
        with self.assertRaises(LookupError):
            self.service.submit_turn(
                self.bob.id, alice_session["id"], "should not run")

    def test_turn_history_and_events_are_persisted_per_session(self):
        session = self.service.create_session(self.alice.id, "test")
        turn_id = self.service.submit_turn(
            self.alice.id, session["id"], "hello")
        deadline = time.monotonic() + 5
        while self.service.turn_status(
                self.alice.id, session["id"], turn_id) not in (
                    "completed", "failed"):
            if time.monotonic() > deadline:
                self.fail("Agent turn did not finish")
            time.sleep(0.01)

        self.assertEqual(
            self.service.turn_status(self.alice.id, session["id"], turn_id),
            "completed")
        events = self.service.events(
            self.alice.id, session["id"], turn_id)
        self.assertEqual(
            [event["type"] for event in events],
            ["turn.queued", "turn.started", "user.message",
             "assistant.message", "turn.completed"])
        stored = self.store.load_session(self.alice.id, session["id"])
        self.assertEqual(stored["messages"][-1]["content"], "answer: hello")

    def test_same_user_sessions_keep_independent_histories(self):
        first = self.service.create_session(self.alice.id, "first")
        second = self.service.create_session(self.alice.id, "second")
        first_turn = self.service.submit_turn(
            self.alice.id, first["id"], "first prompt")
        second_turn = self.service.submit_turn(
            self.alice.id, second["id"], "second prompt")

        for session, turn_id in ((first, first_turn), (second, second_turn)):
            deadline = time.monotonic() + 5
            while self.service.turn_status(
                    self.alice.id, session["id"], turn_id) not in (
                        "completed", "failed"):
                if time.monotonic() > deadline:
                    self.fail("Agent turn did not finish")
                time.sleep(0.01)

        first_messages = self.store.load_session(
            self.alice.id, first["id"])["messages"]
        second_messages = self.store.load_session(
            self.alice.id, second["id"])["messages"]
        self.assertEqual(first_messages[0]["content"], "first prompt")
        self.assertEqual(second_messages[0]["content"], "second prompt")
        self.assertEqual(len(first_messages), 2)
        self.assertEqual(len(second_messages), 2)

    def test_queued_turn_can_be_cancelled(self):
        started = threading.Event()
        release = threading.Event()

        class BlockingEngine:
            def run_turn(self, messages, prompt, emit, cancel_event=None):
                messages.append({"role": "user", "content": prompt})
                emit("user.message", {"content": prompt})
                started.set()
                release.wait(timeout=5)
                if cancel_event and cancel_event.is_set():
                    raise TurnCancelled
                messages.append({"role": "assistant", "content": "finished"})
                emit("assistant.message", {"content": "finished"})

        service = AgentService(self.store, BlockingEngine(), max_workers=1)
        self.addCleanup(service.close)
        session = service.create_session(self.alice.id, "cancel")
        active_turn = service.submit_turn(
            self.alice.id, session["id"], "active")
        self.assertTrue(started.wait(timeout=2))
        queued_turn = service.submit_turn(
            self.alice.id, session["id"], "queued")
        self.assertEqual(
            service.cancel_turn(self.alice.id, session["id"], queued_turn),
            "cancelled")
        release.set()
        deadline = time.monotonic() + 5
        while service.turn_status(
                self.alice.id, session["id"], active_turn) not in (
                    "completed", "failed"):
            if time.monotonic() > deadline:
                self.fail("Active test turn did not finish")
            time.sleep(0.01)
        self.assertEqual(
            service.turn_status(self.alice.id, session["id"], queued_turn),
            "cancelled")

    def test_turn_queue_has_a_bounded_capacity(self):
        started = threading.Event()
        release = threading.Event()

        class BlockingEngine:
            def run_turn(self, messages, prompt, emit, cancel_event=None):
                messages.append({"role": "user", "content": prompt})
                started.set()
                release.wait(timeout=5)
                messages.append({"role": "assistant", "content": "finished"})

        service = AgentService(
            self.store, BlockingEngine(), max_workers=1, max_queue=0)
        self.addCleanup(service.close)
        session = service.create_session(self.alice.id, "capacity")
        turn_id = service.submit_turn(
            self.alice.id, session["id"], "accepted")
        self.assertTrue(started.wait(timeout=2))
        with self.assertRaisesRegex(RuntimeError, "Agent is busy"):
            service.submit_turn(self.alice.id, session["id"], "rejected")
        release.set()
        deadline = time.monotonic() + 5
        while service.turn_status(
                self.alice.id, session["id"], turn_id) not in (
                    "completed", "failed"):
            if time.monotonic() > deadline:
                self.fail("Capacity test turn did not finish")
            time.sleep(0.01)

    def test_cli_rejects_plain_http_remote_endpoints(self):
        self.assertEqual(_service_url("http://localhost:8765"), "http://localhost:8765")
        with self.assertRaises(ValueError):
            _service_url("http://agent.example.com")
        self.assertEqual(
            _service_url("https://agent.example.com"),
            "https://agent.example.com")
        self.assertFalse(
            _should_use_environment_proxy("http://127.0.0.1:8765"))
        self.assertFalse(
            _should_use_environment_proxy("http://[::1]:8765"))
        self.assertTrue(
            _should_use_environment_proxy("https://agent.example.com"))

    def test_workspace_source_copy_excludes_secrets_and_git_metadata(self):
        source = Path(self.temp.name) / "source"
        source.mkdir()
        (source / "keep.txt").write_text("project file")
        (source / ".env").write_text("SECRET=not-for-copy")
        git_dir = source / ".git"
        git_dir.mkdir()
        (git_dir / "config").write_text("credentials")
        with mock.patch.dict(os.environ, {
                "AGENT_DATA_DIR": str(Path(self.temp.name) / "isolated-data"),
                "AGENT_WORKSPACE_SOURCE": str(source)}):
            workspace = ensure_user_workspace("user-one")
        self.assertEqual((workspace / "keep.txt").read_text(), "project file")
        self.assertFalse((workspace / ".env").exists())
        self.assertFalse((workspace / ".git").exists())

    def test_http_auth_ownership_and_sse(self):
        app_service = AgentService(self.store, FakeEngine(), max_workers=2)
        app = create_app(self.store, app_service)
        self.addCleanup(app_service.close)

        async def make_requests():
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                    transport=transport, base_url="http://testserver") as client:
                page = await client.get("/")
                self.assertEqual(page.status_code, 200)
                self.assertIn("NetAnalysis Agent", page.text)
                script = await client.get("/static/app.js")
                self.assertEqual(script.status_code, 200)

                registered = await client.post(
                    "/auth/register",
                    json={"username": "Charlie", "password": "charlie-test-password"})
                self.assertEqual(registered.status_code, 201)
                self.assertEqual(
                    registered.json()["user"]["username"], "charlie")
                duplicate = await client.post(
                    "/auth/register",
                    json={"username": "charlie", "password": "another-test-password"})
                self.assertEqual(duplicate.status_code, 409)

                charlie_login = await client.post(
                    "/auth/login",
                    json={"username": "charlie", "password": "charlie-test-password"})
                self.assertEqual(charlie_login.status_code, 200)
                charlie_headers = {
                    "Authorization":
                        f"Bearer {charlie_login.json()['access_token']}"}

                alice_login = await client.post(
                    "/auth/login",
                    json={"username": "alice", "password": "alice-test-password"})
                bob_login = await client.post(
                    "/auth/login",
                    json={"username": "bob", "password": "bob-test-password"})
                self.assertEqual(alice_login.status_code, 200)
                self.assertEqual(bob_login.status_code, 200)

                alice_headers = {
                    "Authorization":
                        f"Bearer {alice_login.json()['access_token']}"}
                bob_headers = {
                    "Authorization":
                        f"Bearer {bob_login.json()['access_token']}"}
                created = await client.post(
                    "/sessions", headers=alice_headers,
                    json={"title": "private"})
                session_id = created.json()["id"]
                owned_session = await client.get(
                    f"/sessions/{session_id}", headers=alice_headers)
                self.assertEqual(owned_session.status_code, 200)
                self.assertEqual(owned_session.json()["messages"], [])
                hidden_session = await client.get(
                    f"/sessions/{session_id}", headers=charlie_headers)
                self.assertEqual(hidden_session.status_code, 404)
                denied = await client.post(
                    f"/sessions/{session_id}/turns",
                    headers=bob_headers, json={"prompt": "not yours"})
                self.assertEqual(denied.status_code, 404)

                queued = await client.post(
                    f"/sessions/{session_id}/turns",
                    headers=alice_headers, json={"prompt": "hello"})
                self.assertEqual(queued.status_code, 202)
                turn_id = queued.json()["turn_id"]
                events = await client.get(
                    f"/sessions/{session_id}/turns/{turn_id}/events",
                    headers=alice_headers)
                self.assertEqual(events.status_code, 200)
                self.assertIn("event: assistant.message", events.text)
                self.assertIn('"schema_version": 1', events.text)
                self.assertIn("answer: hello", events.text)
                logout = await client.post(
                    "/auth/logout", headers=charlie_headers)
                self.assertEqual(logout.status_code, 204)
                revoked = await client.get(
                    "/sessions", headers=charlie_headers)
                self.assertEqual(revoked.status_code, 401)

        with mock.patch("service_store.PASSWORD_ITERATIONS", 1000):
            asyncio.run(make_requests())


if __name__ == "__main__":
    unittest.main()
