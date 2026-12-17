import json
import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import Callable

from agent_engine import AgentEngine
from service_store import ServiceStore


logger = logging.getLogger(__name__)


class AgentService:
    def __init__(self, store: ServiceStore, engine: AgentEngine | None = None,
                 max_workers: int = 2):
        self.store = store
        self.engine = engine or AgentEngine()
        self.executor = ThreadPoolExecutor(
            max_workers=max_workers, thread_name_prefix="agent-turn")
        self._session_locks: dict[str, threading.Lock] = {}
        self._locks_guard = threading.Lock()

    def create_session(self, owner_id: str, title: str) -> dict:
        return self.store.create_session(owner_id, title)

    def list_sessions(self, owner_id: str) -> list[dict]:
        return self.store.list_sessions(owner_id)

    def submit_turn(self, owner_id: str, session_id: str, prompt: str) -> str:
        if not prompt.strip():
            raise ValueError("Prompt must not be empty")
        if len(prompt) > 20_000:
            raise ValueError("Prompt exceeds 20000 characters")
        if self.store.load_session(owner_id, session_id) is None:
            raise LookupError("Session not found")

        turn_id = self.store.create_turn(owner_id, session_id)
        self.store.append_event(
            session_id, turn_id, "turn.queued", {"turn_id": turn_id})
        try:
            self.executor.submit(self._run_turn, owner_id, session_id,
                                 turn_id, prompt)
        except Exception as exc:
            self.store.set_turn_status(turn_id, "failed")
            self.store.append_event(
                session_id, turn_id, "turn.failed",
                {"error": "Could not queue turn"})
            raise RuntimeError("Could not queue turn") from exc
        return turn_id

    def _session_lock(self, session_id: str) -> threading.Lock:
        with self._locks_guard:
            return self._session_locks.setdefault(session_id, threading.Lock())

    def _run_turn(self, owner_id: str, session_id: str,
                  turn_id: str, prompt: str):
        with self._session_lock(session_id):
            session = self.store.load_session(owner_id, session_id)
            if session is None:
                self.store.set_turn_status(turn_id, "failed")
                self.store.append_event(
                    session_id, turn_id, "turn.failed",
                    {"error": "Session no longer available"})
                return

            self.store.set_turn_status(turn_id, "running")
            self.store.append_event(
                session_id, turn_id, "turn.started", {"turn_id": turn_id})

            def emit(event_type: str, data: dict):
                self.store.append_event(session_id, turn_id, event_type, data)

            messages = session["messages"]
            try:
                self.engine.run_turn(messages, prompt, emit)
                self.store.save_messages(owner_id, session_id, messages)
                self.store.set_turn_status(turn_id, "completed")
                self.store.append_event(
                    session_id, turn_id, "turn.completed", {"turn_id": turn_id})
            except Exception as exc:
                self.store.save_messages(owner_id, session_id, messages)
                self.store.set_turn_status(turn_id, "failed")
                self.store.append_event(
                    session_id, turn_id, "turn.failed",
                    {"error": f"{type(exc).__name__}: {exc}"})
                logger.exception("Agent turn failed: %s", turn_id)

    def events(self, owner_id: str, session_id: str, turn_id: str,
               after_id: int = 0) -> list[dict]:
        if self.store.turn_status(owner_id, session_id, turn_id) is None:
            raise LookupError("Turn not found")
        return self.store.list_events(owner_id, session_id, turn_id, after_id)

    def turn_status(self, owner_id: str, session_id: str, turn_id: str) -> str:
        status = self.store.turn_status(owner_id, session_id, turn_id)
        if status is None:
            raise LookupError("Turn not found")
        return status

    def close(self):
        self.executor.shutdown(wait=True, cancel_futures=True)
