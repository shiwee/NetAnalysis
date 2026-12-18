# Local agent service

The local service currently supports separate user accounts, sessions, persisted
conversation history, SSE turn events, and a browser chat UI. **Agent tools are
disabled**: it cannot execute shell commands or read/write user workspaces.

## Setup

Install dependencies and configure the model provider in the service process's
environment (or its local `.env` file). Do not copy provider credentials into
user workspaces.

Optionally set:

- `AGENT_DATA_DIR` to choose where the SQLite database and user workspaces live.
- `AGENT_WORKSPACE_SOURCE` to an administrator-managed source directory. New
  users receive a separate copy. `.env` files, `.git` metadata, virtual
  environments, runtime data, and common key/credential files are excluded.
  Existing workspaces are not recopied when this setting changes.

Users can register through the browser UI, or be created from the machine
running the service:

```text
python -m cli create-user alice
```

Start the API in one terminal. It binds to `127.0.0.1` only:

```text
python -m cli serve
```

In another terminal, sign in and start the CLI:

```text
python -m cli login
python -m cli chat
```

The CLI stores its bearer token through the operating system keyring (Windows
Credential Manager on Windows). Use `python -m cli logout` to revoke the token
and remove it from the local keyring. The CLI accepts HTTPS service URLs; plain
HTTP is accepted only for localhost.

The API is intended for one local service process. Do not bind it to a network
interface or expose it through a proxy. The current service does not provide tool sandboxing, per-user OS process
isolation, or a remote deployment security boundary. Keep it bound to localhost;
public registration and the bearer-token web UI are not designed for exposure
to an untrusted network.
Turn processing is bounded to two active and sixteen queued turns by default;
additional submissions receive HTTP 503 until capacity is available.

Conversation messages and turn events are stored in the local SQLite database.
They may contain sensitive user text; protect and back up the data directory
accordingly.
