import os
import shutil
from pathlib import Path


def data_directory() -> Path:
    configured = os.getenv("AGENT_DATA_DIR")
    return Path(configured).expanduser().resolve() if configured else (
        Path.cwd() / ".agent_data").resolve()


def ensure_user_workspace(user_id: str) -> Path:
    workspace = data_directory() / "workspaces" / user_id
    workspace.parent.mkdir(parents=True, exist_ok=True)
    if workspace.exists():
        return workspace

    source_value = os.getenv("AGENT_WORKSPACE_SOURCE")
    if not source_value:
        workspace.mkdir()
        return workspace

    source = Path(source_value).expanduser().resolve(strict=True)
    if not source.is_dir() or source == workspace or workspace in source.parents:
        raise ValueError("AGENT_WORKSPACE_SOURCE must be a separate directory")

    def ignore_private_files(directory: str, names: list[str]) -> set[str]:
        ignored = set()
        for name in names:
            lowered = name.lower()
            if (lowered in {
                    ".git", ".agent_data", ".tasks", ".mailboxes",
                    ".worktrees", ".transcripts", ".task_outputs",
                    ".pytest_cache", "__pycache__", ".venv", "venv",
                    "node_modules",
            } or lowered == ".env" or lowered.startswith(".env.")
                    or lowered.endswith((".pem", ".key"))
                    or lowered in {".netrc", ".npmrc", ".pypirc"}):
                ignored.add(name)
        return ignored

    try:
        shutil.copytree(
            source, workspace, symlinks=True, ignore=ignore_private_files)
    except Exception:
        if workspace.exists():
            shutil.rmtree(workspace)
        raise
    return workspace
