import logging
import threading
from concurrent.futures import Future, ThreadPoolExecutor

from agent_engine import AgentEngine, TurnCancelled
from service_store import ServiceStore


logger = logging.getLogger(__name__)


class AgentService:
    def __init__(self, store: ServiceStore, engine: AgentEngine | None = None,
                 max_workers: int = 2, max_queue: int = 16):
        self.store = store
        self.engine = engine or AgentEngine()
        self.executor = ThreadPoolExecutor(
            max_workers=max_workers, thread_name_prefix="agent-turn")
        self._capacity = threading.BoundedSemaphore(max_workers + max_queue)
        self._session_locks: dict[str, threading.Lock] = {}
        self._locks_guard = threading.Lock()
        self._turn_futures: dict[str, Future] = {}
        self._turn_cancellations: dict[str, threading.Event] = {}
        self._capacity_held: set[str] = set()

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
        if not self._capacity.acquire(blocking=False):
            raise RuntimeError("Agent is busy; try again shortly")

        turn_id = None
        try:
            turn_id = self.store.create_turn(owner_id, session_id)
            with self._locks_guard:
                self._capacity_held.add(turn_id)
            self.store.append_event(
                session_id, turn_id, "turn.queued", {"turn_id": turn_id})
            cancel_event = threading.Event()
            with self._locks_guard:
                self._turn_cancellations[turn_id] = cancel_event
            future = self.executor.submit(
                self._run_turn, owner_id, session_id, turn_id, prompt,
                cancel_event)
            with self._locks_guard:
                if turn_id in self._turn_cancellations:
                    self._turn_futures[turn_id] = future
        except Exception as exc:
            if turn_id is None:
                self._capacity.release()
            else:
                try:
                    self.store.append_event(
                        session_id, turn_id, "turn.failed",
                        {"error": "Could not queue turn"})
                    self.store.set_turn_status(turn_id, "failed")
                finally:
                    self._forget_turn(turn_id)
            raise RuntimeError("Could not queue turn") from exc
        return turn_id

    def _session_lock(self, session_id: str) -> threading.Lock:
        with self._locks_guard:
            return self._session_locks.setdefault(session_id, threading.Lock())

    def _forget_turn(self, turn_id: str):
        release_capacity = False
        with self._locks_guard:
            self._turn_futures.pop(turn_id, None)
            self._turn_cancellations.pop(turn_id, None)
            if turn_id in self._capacity_held:
                self._capacity_held.remove(turn_id)
                release_capacity = True
        if release_capacity:
            self._capacity.release()

    def _run_turn(self, owner_id: str, session_id: str,
                  turn_id: str, prompt: str,
                  cancel_event: threading.Event):
        try:
            with self._session_lock(session_id):
                session = self.store.load_session(owner_id, session_id)
                if session is None:
                    self.store.append_event(
                        session_id, turn_id, "turn.failed",
                        {"error": "Session no longer available"})
                    self.store.set_turn_status(turn_id, "failed")
                    return

                self.store.set_turn_status(turn_id, "running")
                self.store.append_event(
                    session_id, turn_id, "turn.started", {"turn_id": turn_id})

                def emit(event_type: str, data: dict):
                    self.store.append_event(session_id, turn_id, event_type, data)

                messages = session["messages"]
                try:
                    self.engine.run_turn(messages, prompt, emit, cancel_event)
                    self.store.save_messages(owner_id, session_id, messages)
                    self.store.append_event(
                        session_id, turn_id, "turn.completed", {"turn_id": turn_id})
                    self.store.set_turn_status(turn_id, "completed")
                except TurnCancelled:
                    self.store.save_messages(owner_id, session_id, messages)
                    self.store.append_event(
                        session_id, turn_id, "turn.cancelled", {"turn_id": turn_id})
                    self.store.set_turn_status(turn_id, "cancelled")
                except Exception as exc:
                    self.store.save_messages(owner_id, session_id, messages)
                    self.store.append_event(
                        session_id, turn_id, "turn.failed",
                        {"error": "Agent turn failed",
                         "error_type": type(exc).__name__})
                    self.store.set_turn_status(turn_id, "failed")
                    logger.error("Agent turn failed turn_id=%s error_type=%s",
                                 turn_id, type(exc).__name__)
        finally:
            self._forget_turn(turn_id)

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

    def cancel_turn(self, owner_id: str, session_id: str, turn_id: str) -> str:
        current = self.store.turn_status(owner_id, session_id, turn_id)
        if current is None:
            raise LookupError("Turn not found")
        if current in ("completed", "failed", "cancelled"):
            return current
        with self._locks_guard:
            cancel_event = self._turn_cancellations.get(turn_id)
            future = self._turn_futures.get(turn_id)
        if cancel_event is None:
            return current
        cancel_event.set()
        if future and future.cancel():
            self.store.append_event(
                session_id, turn_id, "turn.cancelled", {"turn_id": turn_id})
            self.store.set_turn_status(turn_id, "cancelled")
            self._forget_turn(turn_id)
            return "cancelled"
        return "cancellation_requested"

    def close(self):
        self.executor.shutdown(wait=True)
