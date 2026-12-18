import argparse
import getpass
import json
import os
import sys
from urllib.parse import urlparse

import httpx


KEYRING_SERVICE = "netanalysis-agent"
DEFAULT_SERVICE_URL = "http://127.0.0.1:8765"


def _service_url(value: str) -> str:
    parsed = urlparse(value)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("Service URL must be an absolute HTTP(S) URL")
    if parsed.scheme == "http" and parsed.hostname not in (
            "127.0.0.1", "localhost", "::1"):
        raise ValueError("Non-local agent services must use HTTPS")
    return value.rstrip("/")


def _should_use_environment_proxy(service_url: str) -> bool:
    hostname = urlparse(service_url).hostname
    return hostname not in ("127.0.0.1", "localhost", "::1")


def _keyring():
    try:
        import keyring
    except ImportError as exc:
        raise RuntimeError(
            "Secure token storage is unavailable; install project requirements") from exc
    return keyring


def _active_username() -> str | None:
    return _keyring().get_password(KEYRING_SERVICE, "active-username")


def _token(username: str) -> str | None:
    return _keyring().get_password(KEYRING_SERVICE, f"token:{username}")


def _authenticated_client(base_url: str) -> tuple[httpx.Client, str]:
    base_url = _service_url(base_url)
    username = _active_username()
    if not username:
        raise RuntimeError("Not logged in. Run `python -m cli login` first.")
    token = _token(username)
    if not token:
        raise RuntimeError("No saved access token. Run `python -m cli login`.")
    client = httpx.Client(
        base_url=base_url.rstrip("/"),
        headers={"Authorization": f"Bearer {token}"},
        timeout=30,
        trust_env=_should_use_environment_proxy(base_url),
    )
    return client, username


def create_user(username: str):
    from service_store import ServiceStore

    password = getpass.getpass("New password (12-1024 characters): ")
    confirmation = getpass.getpass("Confirm password: ")
    if password != confirmation:
        raise ValueError("Passwords do not match")
    user = ServiceStore().create_user(username, password)
    print(f"Created user {user.username} ({user.id})")


def login(base_url: str):
    base_url = _service_url(base_url)
    username = input("Username: ").strip().lower()
    password = getpass.getpass("Password: ")
    with httpx.Client(
            base_url=base_url.rstrip("/"), timeout=15,
            trust_env=_should_use_environment_proxy(base_url)) as client:
        response = client.post(
            "/auth/login", json={"username": username, "password": password})
        response.raise_for_status()
    result = response.json()
    keyring = _keyring()
    keyring.set_password(
        KEYRING_SERVICE, f"token:{result['user']['username']}",
        result["access_token"])
    keyring.set_password(
        KEYRING_SERVICE, "active-username", result["user"]["username"])
    print(f"Logged in as {result['user']['username']}")


def logout(base_url: str):
    base_url = _service_url(base_url)
    username = _active_username()
    if not username:
        print("Not logged in.")
        return
    keyring = _keyring()
    token = _token(username)
    if token:
        try:
            with httpx.Client(
                    base_url=base_url.rstrip("/"),
                    headers={"Authorization": f"Bearer {token}"},
                    timeout=10,
                    trust_env=_should_use_environment_proxy(base_url)) as client:
                response = client.post("/auth/logout")
                response.raise_for_status()
        finally:
            keyring.delete_password(KEYRING_SERVICE, f"token:{username}")
    keyring.delete_password(KEYRING_SERVICE, "active-username")
    print(f"Logged out {username}")


def list_sessions(base_url: str):
    base_url = _service_url(base_url)
    with _authenticated_client(base_url)[0] as client:
        response = client.get("/sessions")
        response.raise_for_status()
    sessions = response.json()["sessions"]
    if not sessions:
        print("No sessions.")
        return
    for session in sessions:
        print(f"{session['id']}  {session['title']}")


def _stream_turn(client: httpx.Client, session_id: str, prompt: str):
    response = client.post(
        f"/sessions/{session_id}/turns", json={"prompt": prompt})
    response.raise_for_status()
    turn_id = response.json()["turn_id"]
    print("Agent is working...")
    try:
        with client.stream(
                "GET", f"/sessions/{session_id}/turns/{turn_id}/events",
                timeout=None) as event_response:
            event_response.raise_for_status()
            event_type = ""
            for line in event_response.iter_lines():
                if line.startswith("event:"):
                    event_type = line[6:].strip()
                elif line.startswith("data:"):
                    data = json.loads(line[5:].strip())
                    if event_type == "assistant.message":
                        print(data["content"])
                    elif event_type == "turn.failed":
                        print(f"Turn failed: {data['error']}", file=sys.stderr)
                elif not line:
                    event_type = ""
    except KeyboardInterrupt:
        response = client.post(
            f"/sessions/{session_id}/turns/{turn_id}/cancel")
        response.raise_for_status()
        print(f"Cancellation status: {response.json()['status']}")


def chat(base_url: str):
    client, username = _authenticated_client(base_url)
    try:
        response = client.get("/sessions")
        response.raise_for_status()
        sessions = response.json()["sessions"]
        if sessions:
            session_id = sessions[0]["id"]
        else:
            response = client.post(
                "/sessions", json={"title": "CLI conversation"})
            response.raise_for_status()
            session_id = response.json()["id"]

        print(f"Chatting as {username}. Commands: :new, :sessions, :use ID, :quit")
        while True:
            try:
                prompt = input("you> ").strip()
            except (EOFError, KeyboardInterrupt):
                print()
                return
            if prompt in (":quit", ":exit"):
                return
            if prompt == ":new":
                response = client.post(
                    "/sessions", json={"title": "CLI conversation"})
                response.raise_for_status()
                session_id = response.json()["id"]
                print(f"Using session {session_id}")
                continue
            if prompt == ":sessions":
                response = client.get("/sessions")
                response.raise_for_status()
                for item in response.json()["sessions"]:
                    print(f"{item['id']}  {item['title']}")
                continue
            if prompt.startswith(":use "):
                session_id = prompt[5:].strip()
                if not session_id:
                    print("Usage: :use SESSION_ID")
                else:
                    print(f"Using session {session_id}")
                continue
            if not prompt:
                continue
            _stream_turn(client, session_id, prompt)
    finally:
        client.close()


def serve(port: int):
    import uvicorn

    uvicorn.run("api:app", host="127.0.0.1", port=port, workers=1)


def main(argv: list[str] | None = None):
    parser = argparse.ArgumentParser(description="Local multi-user agent client")
    parser.add_argument(
        "--url", default=os.getenv("AGENT_SERVICE_URL", DEFAULT_SERVICE_URL),
        help="Agent service URL (default: localhost)")
    subparsers = parser.add_subparsers(dest="command")
    serve_parser = subparsers.add_parser(
        "serve", help="Run the localhost-only agent service")
    serve_parser.add_argument("--port", type=int, default=8765)
    create_user_parser = subparsers.add_parser(
        "create-user", help="Create a local service account")
    create_user_parser.add_argument("username")
    subparsers.add_parser("login", help="Log into the agent service")
    subparsers.add_parser("logout", help="Log out and revoke the current token")
    subparsers.add_parser("sessions", help="List your sessions")
    subparsers.add_parser("chat", help="Start an interactive chat")
    args = parser.parse_args(argv)

    try:
        if args.command == "serve":
            serve(args.port)
        elif args.command == "create-user":
            create_user(args.username)
        elif args.command == "login":
            login(args.url)
        elif args.command == "logout":
            logout(args.url)
        elif args.command == "sessions":
            list_sessions(args.url)
        else:
            chat(args.url)
    except (httpx.HTTPError, RuntimeError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
