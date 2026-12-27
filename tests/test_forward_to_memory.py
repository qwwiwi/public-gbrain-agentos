"""A forward to the inbox bot reaches shared memory on a default install.

Real pieces: the ``secrets.env`` block of ``scripts/install.sh``, the memory-mcp
server over HTTP, ``hooks/save-to-raw.sh`` and the ``.mcp.json`` template.
Only Postgres is faked.
"""
from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
HOOK = REPO_ROOT / "inbox-agent" / "hooks" / "save-to-raw.sh"
MCP_JSON_TEMPLATE = REPO_ROOT / "inbox-agent" / "config" / ".mcp.json.template"

# The scopes AGENT.md and docs/setup.md give the inbox-agent token.
INBOX_SCOPES = ["30-decisions", "50-external", "50-knowledge", "90-inbox"]

SERVER_WITH_FAKE_DB = f"""
import services.memory_mcp.server as server

class FakePool:
    async def fetchrow(self, query, *args):
        if "agent_tokens" in query:
            return {{"agent": "inbox-agent", "can_write_scopes": {INBOX_SCOPES!r},
                    "can_read_scopes": {INBOX_SCOPES!r}}}
        return None

    async def fetchval(self, query, *args):
        if "INSERT INTO documents" in query and "BROKEN-DB" in args[2]:
            raise RuntimeError("database is down")
        return 1

    async def execute(self, query, *args):
        return "INSERT 0 1"

    # One connection and one transaction: the pool itself stands in for both.
    def acquire(self):
        return self

    def transaction(self):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return None

async def get_pool(*args, **kwargs):
    return FakePool()

async def close_pool():
    return None

server.get_pool, server.close_pool = get_pool, close_pool
server.main()
"""


@dataclass(frozen=True)
class Brain:
    """A running memory-mcp and the vault it writes to."""

    url: str
    vault: Path


def _installer_env(tmp_path: Path) -> dict[str, str]:
    """Run the secrets.env section of install.sh and parse what it wrote."""
    text = (REPO_ROOT / "scripts" / "install.sh").read_text(encoding="utf-8")
    start = text.index('note "8. secrets.env"')
    end = text.index("# Also write a private install-time .env")
    etc = tmp_path / "etc"
    etc.mkdir()
    helpers = text[text.index("# 0. Logging helpers") : text.index("REPO_ROOT=")]
    preamble = f"""
set -euo pipefail
{helpers}
log() {{ :; }}; note() {{ :; }}; chown() {{ :; }}
ETC_DIR='{etc}'; SERVICE_USER=gbrain
PG_HOST=localhost PG_PORT=5432 PG_DATABASE=gbrain PG_USER=gbrain PG_PASSWORD=test
VAULT_ROOT='{tmp_path / "vault"}'; LOG_DIR='{tmp_path}'; STATE_DIR='{tmp_path}'
"""
    subprocess.run(["bash", "-c", preamble + text[start:end]], check=True)
    env: dict[str, str] = {}
    for line in (etc / "secrets.env").read_text(encoding="utf-8").splitlines():
        if line and not line.startswith("#"):
            key, _, value = line.partition("=")
            env[key] = value
    return env


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@pytest.fixture()
def brain(tmp_path: Path) -> Iterator[Brain]:
    port = _free_port()
    env = {
        "PATH": os.environ["PATH"],
        "PYTHONPATH": str(REPO_ROOT),
        "PYTHONDONTWRITEBYTECODE": "1",
        "MCP_PORT": str(port),
        **_installer_env(tmp_path),
    }
    log = (tmp_path / "server.log").open("w")
    proc = subprocess.Popen(
        [sys.executable, "-c", SERVER_WITH_FAKE_DB],
        env=env, cwd=tmp_path, stdout=log, stderr=log,
    )
    try:
        deadline = time.monotonic() + 30
        while True:
            try:
                socket.create_connection(("127.0.0.1", port), timeout=1).close()
                break
            except OSError:
                if proc.poll() is not None or time.monotonic() > deadline:
                    pytest.fail((tmp_path / "server.log").read_text())
                time.sleep(0.1)
        yield Brain(url=f"http://127.0.0.1:{port}/mcp", vault=tmp_path / "vault")
    finally:
        proc.terminate()
        proc.wait(timeout=10)
        log.close()


def _forward(
    tmp_path: Path, brain: Brain, text: str
) -> subprocess.CompletedProcess[str]:
    """Run the hook the way bot.py does.

    ``MCP_URL`` stays unset: neither install-local.sh nor the bot service
    sets it, so the hook has only ``.mcp.json`` to go by.
    """
    home = tmp_path / "inbox"
    (home / ".claude").mkdir(parents=True, exist_ok=True)
    config = json.loads(MCP_JSON_TEMPLATE.read_text(encoding="utf-8"))
    server = config["mcpServers"]["gbrain-memory"]
    server["url"] = brain.url
    server["headers"]["Authorization"] = "Bearer test-token"
    (home / ".claude" / ".mcp.json").write_text(json.dumps(config))
    return subprocess.run(
        ["bash", str(HOOK), text, "", "telegram"],
        capture_output=True,
        encoding="utf-8",
        env={
            "PATH": os.environ["PATH"],
            "HOME": str(tmp_path),
            "INBOX_AGENT_HOME": str(home),
        },
        check=True,
        timeout=40,
    )


def _hook_log(tmp_path: Path) -> str:
    return (tmp_path / "inbox" / "logs" / "save-to-raw.log").read_text(encoding="utf-8")


@pytest.mark.skipif(shutil.which("curl") is None, reason="curl not installed")
@pytest.mark.parametrize(
    ("text", "folder"),
    [
        ("Look at this https://example.com/some-article", "web"),
        ("A plain thought worth keeping", "text"),
        # Longer than the 80-byte title cut, with two-byte letters.
        ("Мысль: " + "очень длинная заметка про агентов " * 5, "text"),
    ],
    ids=["link", "text", "long-russian-text"],
)
def test_forward_reaches_shared_memory(
    tmp_path: Path, brain: Brain, text: str, folder: str
) -> None:
    done = _forward(tmp_path, brain, text)

    notes = list((brain.vault / "50-external" / folder).glob("*.md"))
    assert len(notes) == 1, _hook_log(tmp_path)
    assert text.strip() in notes[0].read_text(encoding="utf-8")
    assert done.stdout == ""  # nothing to warn the user about


@pytest.mark.skipif(shutil.which("curl") is None, reason="curl not installed")
@pytest.mark.parametrize("failure", ["tool-error", "server-down"])
def test_user_is_told_when_the_note_was_not_saved(
    tmp_path: Path, brain: Brain, failure: str
) -> None:
    target = brain
    if failure == "server-down":
        target = Brain(url=f"http://127.0.0.1:{_free_port()}/mcp", vault=brain.vault)

    done = _forward(tmp_path, target, "BROKEN-DB мысль")

    assert "не сохранена" in done.stdout, _hook_log(tmp_path)
    assert "gbrain write ok" not in _hook_log(tmp_path)
