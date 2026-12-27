"""``NAME=`` in an env file means "use the default", not a crash at start-up."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent

# Telethon is not a dependency of this repository: stand-ins for its imports.
FAKE_TELETHON = """
import importlib.abc, importlib.machinery, sys
from unittest.mock import MagicMock

class Fake(importlib.abc.MetaPathFinder, importlib.abc.Loader):
    def find_spec(self, name, path=None, target=None):
        if name.split(".")[0] in ("telethon", "pythonjsonlogger"):
            return importlib.machinery.ModuleSpec(name, self, is_package=True)
    def create_module(self, spec):
        module = MagicMock(__spec__=spec, __path__=[])
        module.errors.FloodWaitError = module.FloodWaitError = type("E", (Exception,), {})
        module.jsonlogger.JsonFormatter = lambda *a, **k: __import__("logging").Formatter()
        return module
    def exec_module(self, module):
        pass

sys.meta_path.insert(0, Fake())
sys.path.insert(0, "skills/telegram-chip")
import telegram_core as core
"""


def _python(code: str, **env: str) -> str:
    done = subprocess.run(
        [sys.executable, "-c", code],
        cwd=REPO_ROOT,
        env={"PATH": os.environ["PATH"], "PYTHONDONTWRITEBYTECODE": "1", **env},
        capture_output=True,
        encoding="utf-8",
        timeout=60,
    )
    assert done.returncode == 0, done.stderr[-2000:]
    return done.stdout.strip().splitlines()[-1]


@pytest.mark.parametrize(
    ("name", "expression", "default"),
    [
        ("CHIP_MEDIA_MAX_BYTES", "core.MEDIA_MAX_BYTES", "52428800"),
        ("TELEGRAM_API_ID", "core.TELEGRAM_API_ID", "0"),
        ("CHIP_MEDIA_CACHE_DIR", "core.MEDIA_CACHE_DIR.name", "media-cache"),
        ("CHIP_TRANSCRIBE_MODEL", "core.GROQ_MODEL", "whisper-large-v3-turbo"),
        ("CHIP_TRANSCRIBE_LANGUAGE", "core.GROQ_LANGUAGE", "ru"),
        ("TELEGRAM_SESSION_NAME", "core.TELEGRAM_SESSION_NAME", "telegram_session"),
        ("TELEGRAM_CORE_LOCK_PATH", "core.LOCK_PATH", "/tmp/telegram-core.lock"),
    ],
)
def test_telegram_chip_starts_with_an_empty_setting(
    name: str, expression: str, default: str
) -> None:
    assert _python(f"{FAKE_TELETHON}\nprint({expression})", **{name: ""}) == default


@pytest.mark.parametrize(
    ("name", "field", "default"),
    [
        ("PG_PORT", "pg_port", "5432"),
        ("GBRAIN_RRF_WEIGHT_BM25", "rrf_weight_bm25", "0.4"),
        ("GBRAIN_RRF_WEIGHT_VEC", "rrf_weight_vec", "0.6"),
        ("GBRAIN_DIVERSIFY_MAX", "diversify_max", "0"),
        ("GBRAIN_SUPERSEDE_AUTO", "supersede_auto_threshold", "0.85"),
        ("GBRAIN_SUPERSEDE_HINT", "supersede_hint_threshold", "0.7"),
        ("HMAC_TIMESTAMP_TOLERANCE_SECONDS", "hmac_timestamp_tolerance_seconds", "300"),
        ("GBRAIN_HMAC_AUTH_ENABLED", "hmac_auth_enabled", "True"),
    ],
)
def test_services_start_with_an_empty_setting(name: str, field: str, default: str) -> None:
    code = (
        "from services.shared.config import Config\n"
        f"print(Config(pg_password='x', mcp_port=1).{field})"
    )

    assert _python(code, **{name: ""}) == default


@pytest.mark.parametrize(
    ("server", "port"),
    [("memory_mcp", 8767), ("recall_mcp", 8768), ("swarm_mcp", 8766), ("task_mcp", 8769)],
)
def test_server_starts_with_an_empty_port(server: str, port: int) -> None:
    # As systemd starts them: ``python -m services.<name>.server``.
    code = (
        "import runpy, uvicorn\n"
        "uvicorn.run = lambda app, **kw: print(kw['port'])\n"
        f"runpy.run_module('services.{server}.server', run_name='__main__')"
    )

    assert _python(code, MCP_PORT="", PG_PASSWORD="x") == str(port)


def test_swarm_worker_starts_with_an_empty_chat_id() -> None:
    code = "import services.swarm_mcp.worker as w; print(w.OWNER_CHAT_ID)"

    assert _python(code, OWNER_CHAT_ID="", PG_PASSWORD="x") == "0"


def test_ingest_worker_starts_with_an_empty_port() -> None:
    code = (
        "import services.ingest_worker.worker\n"
        "from services.shared.config import Config\n"
        "print(Config().mcp_port)"
    )

    assert _python(code, MCP_PORT="", PG_PASSWORD="x") == "0"


@pytest.mark.parametrize(
    ("name", "expression", "default"),
    [("WEBHOOK_PORT", "w.PORT", "8091"), ("HMAC_TOLERANCE_SECONDS", "w.TOLERANCE", "300")],
)
def test_webhook_listener_starts_with_an_empty_setting(
    name: str, expression: str, default: str
) -> None:
    code = (
        "import sys; from unittest.mock import MagicMock\n"
        "sys.modules['aiohttp'] = MagicMock()\n"
        "sys.path.insert(0, 'agent-template/scripts')\n"
        f"import webhook_listener as w; print({expression})"
    )
    env = {name: "", "WEBHOOK_BEARER_FILE": str(REPO_ROOT / "LICENSE")}

    assert _python(code, **env) == default


@pytest.mark.parametrize(
    ("script", "call"),
    [("issue-agent-token.py", "m._resolve_db_kwargs()"), ("issue-hmac-secret.py", "m._resolve_db_kwargs()")],
)
def test_token_scripts_accept_an_empty_port(script: str, call: str) -> None:
    code = (
        "import importlib.util\n"
        f"spec = importlib.util.spec_from_file_location('m', 'scripts/{script}')\n"
        "m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)\n"
        f"print({call}['port'])"
    )

    assert _python(code, PG_PORT="", PG_HOST="localhost") == "5432"
