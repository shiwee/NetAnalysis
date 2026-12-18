import hashlib
import hmac
import json
import re
import secrets
import sqlite3
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from workspace_manager import data_directory, ensure_user_workspace


PASSWORD_ITERATIONS = 600_000
TOKEN_LIFETIME_SECONDS = 30 * 24 * 60 * 60
USERNAME_PATTERN = re.compile(r"^[a-z0-9_.-]{3,64}$")
DUMMY_PASSWORD_SALT = b"agent-login-dummy-salt"


@dataclass(frozen=True)
class User:
    id: str
    username: str


class ServiceStore:
    def __init__(self, database_path: Path | None = None):
        data_dir = data_directory()
        self.database_path = (database_path or data_dir / "service.sqlite3").resolve()
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    @contextmanager
    def _connection(self):
        connection = sqlite3.connect(self.database_path, timeout=30)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        try:
            yield connection
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def _initialize(self):
        with self._connection() as connection:
            connection.execute("PRAGMA journal_mode = WAL")
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS users (
                    id TEXT PRIMARY KEY,
                    username TEXT NOT NULL UNIQUE,
                    salt TEXT NOT NULL,
                    password_hash TEXT NOT NULL,
                    workspace_path TEXT NOT NULL,
                    created_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS access_tokens (
                    token_hash TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    expires_at REAL NOT NULL,
                    revoked_at REAL
                );
                CREATE TABLE IF NOT EXISTS sessions (
                    id TEXT PRIMARY KEY,
                    owner_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    title TEXT NOT NULL,
                    messages_json TEXT NOT NULL DEFAULT '[]',
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS sessions_owner_updated
                    ON sessions(owner_id, updated_at DESC);
                CREATE TABLE IF NOT EXISTS turns (
                    id TEXT PRIMARY KEY,
                    session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
                    owner_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    status TEXT NOT NULL,
                    created_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
                    turn_id TEXT NOT NULL REFERENCES turns(id) ON DELETE CASCADE,
                    schema_version INTEGER NOT NULL DEFAULT 1,
                    event_type TEXT NOT NULL,
                    data_json TEXT NOT NULL,
                    created_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS events_turn_id
                    ON events(turn_id, id);
                """
            )

    @staticmethod
    def _password_digest(password: str, salt: bytes) -> bytes:
        return hashlib.pbkdf2_hmac(
            "sha256", password.encode("utf-8"), salt, PASSWORD_ITERATIONS)

    def create_user(self, username: str, password: str) -> User:
        normalized = username.strip().lower()
        if not USERNAME_PATTERN.fullmatch(normalized):
            raise ValueError("Username must be 3-64 lowercase letters, digits, '.', '_' or '-'")
        if not 12 <= len(password) <= 1024:
            raise ValueError("Password must contain 12-1024 characters")

        user_id = str(uuid.uuid4())
        salt = secrets.token_bytes(16)
        workspace = data_directory() / "workspaces" / user_id
        try:
            with self._connection() as connection:
                connection.execute(
                    """INSERT INTO users
                       (id, username, salt, password_hash, workspace_path, created_at)
                       VALUES (?, ?, ?, ?, ?, ?)""",
                    (user_id, normalized, salt.hex(),
                     self._password_digest(password, salt).hex(),
                     str(workspace), time.time()),
                )
        except sqlite3.IntegrityError as exc:
            raise ValueError("Username already exists") from exc
        try:
            ensure_user_workspace(user_id)
        except Exception:
            with self._connection() as connection:
                connection.execute("DELETE FROM users WHERE id = ?", (user_id,))
            raise
        return User(user_id, normalized)

    def issue_token(self, username: str, password: str) -> tuple[str, User] | None:
        normalized = username.strip().lower()
        with self._connection() as connection:
            row = connection.execute(
                "SELECT id, username, salt, password_hash FROM users WHERE username = ?",
                (normalized,),
            ).fetchone()
        if row is None:
            self._password_digest(password, DUMMY_PASSWORD_SALT)
            return None
        salt = bytes.fromhex(row["salt"])
        expected = bytes.fromhex(row["password_hash"])
        if not hmac.compare_digest(self._password_digest(password, salt), expected):
            return None

        token = secrets.token_urlsafe(32)
        token_hash = hashlib.sha256(token.encode("ascii")).hexdigest()
        with self._connection() as connection:
            connection.execute(
                "INSERT INTO access_tokens (token_hash, user_id, expires_at) VALUES (?, ?, ?)",
                (token_hash, row["id"], time.time() + TOKEN_LIFETIME_SECONDS),
            )
        return token, User(row["id"], row["username"])

    def user_for_token(self, token: str) -> User | None:
        if len(token) > 256:
            return None
        token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
        with self._connection() as connection:
            row = connection.execute(
                """SELECT users.id, users.username
                   FROM access_tokens
                   JOIN users ON users.id = access_tokens.user_id
                   WHERE access_tokens.token_hash = ?
                     AND access_tokens.revoked_at IS NULL
                     AND access_tokens.expires_at > ?""",
                (token_hash, time.time()),
            ).fetchone()
        return User(row["id"], row["username"]) if row else None

    def revoke_token(self, token: str):
        token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
        with self._connection() as connection:
            connection.execute(
                "UPDATE access_tokens SET revoked_at = ? WHERE token_hash = ?",
                (time.time(), token_hash),
            )

    def create_session(self, owner_id: str, title: str) -> dict:
        session_id = str(uuid.uuid4())
        now = time.time()
        with self._connection() as connection:
            connection.execute(
                """INSERT INTO sessions
                   (id, owner_id, title, messages_json, created_at, updated_at)
                   VALUES (?, ?, ?, '[]', ?, ?)""",
                (session_id, owner_id, title[:120], now, now),
            )
        return {"id": session_id, "title": title[:120], "created_at": now}

    def list_sessions(self, owner_id: str) -> list[dict]:
        with self._connection() as connection:
            rows = connection.execute(
                """SELECT id, title, created_at, updated_at FROM sessions
                   WHERE owner_id = ? ORDER BY updated_at DESC""",
                (owner_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    def load_session(self, owner_id: str, session_id: str) -> dict | None:
        with self._connection() as connection:
            row = connection.execute(
                """SELECT id, owner_id, title, messages_json, created_at, updated_at
                   FROM sessions WHERE id = ? AND owner_id = ?""",
                (session_id, owner_id),
            ).fetchone()
        if row is None:
            return None
        result = dict(row)
        result["messages"] = json.loads(result.pop("messages_json"))
        return result

    def save_messages(self, owner_id: str, session_id: str, messages: list[dict]):
        with self._connection() as connection:
            cursor = connection.execute(
                """UPDATE sessions SET messages_json = ?, updated_at = ?
                   WHERE id = ? AND owner_id = ?""",
                (json.dumps(messages, ensure_ascii=False), time.time(),
                 session_id, owner_id),
            )
            if cursor.rowcount != 1:
                raise LookupError("Session not found")

    def create_turn(self, owner_id: str, session_id: str) -> str:
        turn_id = str(uuid.uuid4())
        with self._connection() as connection:
            session = connection.execute(
                "SELECT 1 FROM sessions WHERE id = ? AND owner_id = ?",
                (session_id, owner_id),
            ).fetchone()
            if session is None:
                raise LookupError("Session not found")
            connection.execute(
                "INSERT INTO turns (id, session_id, owner_id, status, created_at) VALUES (?, ?, ?, 'queued', ?)",
                (turn_id, session_id, owner_id, time.time()),
            )
        return turn_id

    def set_turn_status(self, turn_id: str, status: str):
        with self._connection() as connection:
            connection.execute("UPDATE turns SET status = ? WHERE id = ?",
                               (status, turn_id))

    def turn_status(self, owner_id: str, session_id: str, turn_id: str) -> str | None:
        with self._connection() as connection:
            row = connection.execute(
                """SELECT status FROM turns
                   WHERE id = ? AND session_id = ? AND owner_id = ?""",
                (turn_id, session_id, owner_id),
            ).fetchone()
        return row["status"] if row else None

    def append_event(self, session_id: str, turn_id: str,
                     event_type: str, data: dict) -> int:
        with self._connection() as connection:
            cursor = connection.execute(
                """INSERT INTO events
                   (session_id, turn_id, schema_version,
                    event_type, data_json, created_at)
                   VALUES (?, ?, 1, ?, ?, ?)""",
                (session_id, turn_id, event_type,
                 json.dumps(data, ensure_ascii=False), time.time()),
            )
            return int(cursor.lastrowid)

    def list_events(self, owner_id: str, session_id: str, turn_id: str,
                    after_id: int = 0) -> list[dict]:
        with self._connection() as connection:
            rows = connection.execute(
                """SELECT events.id, events.schema_version,
                          events.event_type, events.data_json, events.created_at
                   FROM events JOIN turns ON turns.id = events.turn_id
                   WHERE turns.owner_id = ? AND events.session_id = ?
                     AND events.turn_id = ? AND events.id > ?
                   ORDER BY events.id""",
                (owner_id, session_id, turn_id, after_id),
            ).fetchall()
        return [
            {"id": row["id"], "schema_version": row["schema_version"],
             "type": row["event_type"],
             "data": json.loads(row["data_json"]), "created_at": row["created_at"]}
            for row in rows
        ]
