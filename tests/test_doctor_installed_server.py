"""The server doctor on an installed server: no false alarms, real faults still seen.

The server is described the way ``install.sh`` leaves it: a systemd unit, a
``secrets.env`` that only root can read, ``.env`` next to the code, a real
Postgres with the migrations and an HTTP port that answers 401 like the
services do.
"""
from __future__ import annotations

import json
import os
import pwd
import subprocess
import sys
import threading
from collections.abc import Iterator
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import asyncpg
import pytest

from scripts import gbrain_doctor as doc

REPO_ROOT = Path(__file__).resolve().parent.parent
MODEL = "intfloat/multilingual-e5-large"
SNAPSHOT = "models--Qdrant--multilingual-e5-large-onnx/snapshots/0000"
PASSWORD = "right-password"
SERVICE_UID = 4242


# ---------------------------------------------------------------------------
# Real services in miniature
# ---------------------------------------------------------------------------


def _psql(pg: dict[str, str], database: str, *args: str) -> str:
    done = subprocess.run(
        ["psql", "-h", pg["PGHOST"], "-U", pg["PGUSER"], "-d", database,
         "-qtA", "-v", "ON_ERROR_STOP=1", *args],
        check=True, capture_output=True, text=True, timeout=60,
        env={**os.environ, "PATH": pg["PATH"]},
    )
    return done.stdout.strip()


@pytest.fixture(scope="module")
def database(postgres: dict[str, str]) -> Iterator[dict[str, str]]:
    """A migrated database whose role has to give its password, like over TCP."""
    have = _psql(postgres, "postgres", "-c",
                 "SELECT 1 FROM pg_available_extensions WHERE name = 'vector'")
    if not have:
        pytest.skip("pgvector is not installed")
    _psql(postgres, "postgres", "-c", "CREATE DATABASE doctor_db")
    _psql(postgres, "postgres", "-c",
          f"CREATE ROLE doctor_role LOGIN SUPERUSER PASSWORD '{PASSWORD}'")
    _psql(postgres, "postgres", "-c",
          "DO $$ BEGIN CREATE ROLE gbrain; EXCEPTION WHEN duplicate_object THEN END $$")
    for migration in sorted((REPO_ROOT / "migrations").glob("*.sql")):
        _psql(postgres, "doctor_db", "-f", str(migration))
    _psql(postgres, "doctor_db", "-c",
          "INSERT INTO agent_tokens (agent, token_sha256) VALUES ('admin', repeat('0', 64))")
    hba = Path(_psql(postgres, "postgres", "-c", "SHOW hba_file"))
    before = hba.read_text()
    hba.write_text("local all doctor_role scram-sha-256\n" + before)
    _psql(postgres, "postgres", "-c", "SELECT pg_reload_conf()")
    try:
        yield {"PG_HOST": postgres["PGHOST"], "PG_PORT": "5432", "PG_DATABASE": "doctor_db",
               "PG_USER": "doctor_role", "PG_PASSWORD": PASSWORD}
    finally:
        hba.write_text(before)
        _psql(postgres, "postgres", "-c", "SELECT pg_reload_conf()")
        _psql(postgres, "postgres", "-c", "DROP DATABASE doctor_db WITH (FORCE)")
        _psql(postgres, "postgres", "-c", "DROP ROLE doctor_role")


def _serve(status: int) -> Iterator[int]:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(status)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server.server_address[1]
    finally:
        server.shutdown()
        server.server_close()


@pytest.fixture
def port_401() -> Iterator[int]:
    yield from _serve(401)


@pytest.fixture
def port_503() -> Iterator[int]:
    yield from _serve(503)


def _closed_port() -> int:
    server = ThreadingHTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler)
    port = server.server_address[1]
    server.server_close()
    return port


def _download_model(cache: Path, files: tuple[str, ...] = ("model.onnx", "model.onnx_data")) -> None:
    """The layout fastembed leaves after a download from HuggingFace."""
    folder = cache / SNAPSHOT
    folder.mkdir(parents=True, exist_ok=True)
    for name in files:
        (folder / name).write_bytes(b"\x00")


def _fake_program(folder: Path, name: str, body: str) -> None:
    folder.mkdir(exist_ok=True)
    program = folder / name
    program.write_text(f"#!/bin/sh\n{body}\n")
    program.chmod(0o755)


# ---------------------------------------------------------------------------
# The installed server
# ---------------------------------------------------------------------------


@dataclass
class Server:
    """Folders of an install plus the identity the doctor believes it has."""

    root: Path
    settings: dict[str, str]
    port: int
    euid: int = 0
    connected_as: list[int] = field(default_factory=list)

    @property
    def install(self) -> Path:
        return self.root / "opt"

    @property
    def etc(self) -> Path:
        return self.root / "etc"

    def write(self, **changed: str) -> None:
        values = {**self.settings, **changed}
        secrets = "".join(f"{key}={value}\n" for key, value in values.items())
        (self.etc / "secrets.env").write_text(secrets)
        ports = "".join(
            f"MCP_{name}_PORT={self.port}\n" for name in ("MEMORY", "RECALL", "SWARM")
        )
        # What install.sh saves next to the code; the services do not read it.
        (self.install / ".env").write_text(ports + "".join(
            f"{key}={value}\n" for key, value in self.settings.items() if key.startswith("PG_") or key == "VAULT_ROOT"
        ))


@pytest.fixture
def server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    database: dict[str, str], port_401: int,
) -> Iterator[Server]:
    install, etc, state = tmp_path / "opt", tmp_path / "etc", tmp_path / "state"
    for folder in (install / "vault", etc, state / "fastembed", tmp_path / "units", tmp_path / "root"):
        folder.mkdir(parents=True)
    _download_model(state / "fastembed")
    (tmp_path / "units" / "gbrain-recall-mcp.service").write_text(
        "[Service]\n"
        "User=gbrain\n"
        f"WorkingDirectory={install}\n"
        "Environment=MCP_PORT=8768\n"
        f"Environment=FASTEMBED_CACHE_PATH={state}/fastembed\n"
        f"Environment=HOME={state}\n"
        f"EnvironmentFile={etc}/secrets.env\n"
    )
    _fake_program(tmp_path / "bin", "crontab", 'echo "no crontab for gbrain" >&2; exit 1')

    install_of = Server(
        tmp_path, {**database, "VAULT_ROOT": str(install / "vault"), "LOG_DIR": "/nonexistent"}, port_401,
    )
    install_of.write()

    # A shell of root right after `sudo`: nothing of gbrain in the environment.
    monkeypatch.setattr(os, "environ", {
        "HOME": str(tmp_path / "root"), "PATH": f"{tmp_path}/bin:{os.environ['PATH']}",
    })
    monkeypatch.setattr(doc, "UNIT_DIR", tmp_path / "units", raising=False)
    account = pwd.struct_passwd(
        ("gbrain", "x", SERVICE_UID, SERVICE_UID, "", str(install), "/usr/sbin/nologin")
    )
    monkeypatch.setattr(pwd, "getpwnam", lambda name: {"gbrain": account}[name])
    monkeypatch.setattr(os, "geteuid", lambda: install_of.euid)
    monkeypatch.setattr(os, "getgroups", lambda: [0])
    monkeypatch.setattr(os, "initgroups", lambda *a: None)
    monkeypatch.setattr(os, "setgroups", lambda *a: None)
    monkeypatch.setattr(os, "setresgid", lambda *a: None)
    monkeypatch.setattr(os, "setresuid", lambda r, e, s: setattr(install_of, "euid", e))

    connect = asyncpg.connect

    async def _connect(**kwargs: object) -> asyncpg.Connection:
        install_of.connected_as.append(install_of.euid)
        return await connect(**kwargs)

    monkeypatch.setattr(asyncpg, "connect", _connect)
    yield install_of


def _doctor(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, dict[str, dict], str]:
    code = doc.main(["--json", *argv])
    out, err = capsys.readouterr()
    rows = {row["name"]: row for row in json.loads(out)} if out.strip() else {}
    return code, rows, err


def _not_ok(rows: dict[str, dict]) -> dict[str, str]:
    return {n: r["message"] for n, r in rows.items() if r["status"] not in ("pass", "skip")}


def test_root_on_a_healthy_server_gets_no_alarm(
    server: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    code, rows, _ = _doctor(capsys)

    assert _not_ok(rows) == {}
    assert code == 0
    for name in ("postgres_reachable", "embedding_queue_depth", "mcp_livez", "fastembed_cache"):
        assert rows[name]["status"] == "pass", rows[name]
    assert server.connected_as == [SERVICE_UID], "the checks have to run as the service user"
    assert server.euid == 0, "root has to come back for --fix"


def test_wrong_password_in_the_server_settings_fails(
    server: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    server.write(PG_PASSWORD="wrong-password")

    code, rows, _ = _doctor(capsys)

    assert code == 1
    assert rows["postgres_reachable"]["status"] == "fail"
    assert "password" in rows["postgres_reachable"]["message"]
    assert "wrong-password" not in json.dumps(rows)


def test_another_user_is_told_the_one_command(
    server: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    server.euid = 1000

    code, rows, err = _doctor(capsys)

    assert code == 2
    assert rows == {}
    assert f"sudo {server.install}/.venv/bin/python {server.install}/scripts/gbrain_doctor.py" in err
    assert server.connected_as == []


def test_service_user_does_not_guess_about_settings_it_cannot_read(
    server: Server, capsys: pytest.CaptureFixture[str], postgres: dict[str, str]
) -> None:
    _psql(postgres, "doctor_db", "-c",
          "UPDATE agent_tokens SET hmac_secret_sha256 = repeat('1', 64)")
    server.euid = SERVICE_UID
    server.etc.chmod(0)
    try:
        code, rows, _ = _doctor(capsys)
    finally:
        server.etc.chmod(0o700)
        _psql(postgres, "doctor_db", "-c", "UPDATE agent_tokens SET hmac_secret_sha256 = NULL")

    assert _not_ok(rows) == {}
    assert code == 0
    assert rows["hmac_secret_health"]["status"] == "skip"
    assert "sudo " in rows["hmac_secret_health"]["message"]


def test_root_reads_its_own_mcp_json_before_leaving_root(
    server: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    (server.root / "root" / ".mcp.json").write_text(json.dumps(
        {"mcpServers": {"memory": {"headers": {"Authorization": "Bearer not-a-known-token-1234"}}}}
    ))

    _, rows, _ = _doctor(capsys)

    assert rows["bearer_mapping"]["status"] == "warn"
    assert "unmatched" in rows["bearer_mapping"]["message"]


def test_fix_restarts_the_services_as_root(
    server: Server, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    server.port = _closed_port()
    server.write()
    restarted_as: list[int] = []
    run = subprocess.run

    def _run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess:
        if command[0] == "systemctl":
            restarted_as.append(server.euid)
            return subprocess.CompletedProcess(command, 0)
        return run(command, **kwargs)

    monkeypatch.setattr(subprocess, "run", _run)
    _fake_program(server.root / "bin", "systemctl", "exit 0")

    code, rows, _ = _doctor(capsys, "--fix", "--yes")

    assert code == 1
    assert rows["mcp_livez"]["status"] == "fail"
    assert restarted_as == [0]


def test_home_is_the_service_users_when_the_unit_names_none(
    server: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    unit = server.root / "units" / "gbrain-recall-mcp.service"
    unit.write_text("".join(
        line for line in unit.read_text().splitlines(keepends=True)
        if not line.startswith("Environment=HOME=")
    ))

    _doctor(capsys)

    # As systemd does for User=: never root's home, which the user cannot enter.
    assert os.environ["HOME"] == str(server.install)


def test_unreadable_unit_is_explained(
    server: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    unit = server.root / "units" / "gbrain-recall-mcp.service"
    unit.chmod(0)

    code, rows, err = _doctor(capsys)

    assert code == 2
    assert rows == {}
    assert "sudo" in err


# ---------------------------------------------------------------------------
# Single checks: healthy and broken
# ---------------------------------------------------------------------------


@pytest.fixture
async def queue(database: dict[str, str]) -> Iterator[asyncpg.Connection]:
    conn = await asyncpg.connect(
        host=database["PG_HOST"], database=database["PG_DATABASE"],
        user=database["PG_USER"], password=database["PG_PASSWORD"],
    )
    transaction = conn.transaction()
    await transaction.start()
    try:
        yield conn
    finally:
        await transaction.rollback()
        await conn.close()


async def _jobs(conn: asyncpg.Connection, count: int, status: str, age: str) -> None:
    """Add ``count`` jobs, created and last changed ``age`` ago."""
    await conn.execute(
        """
        WITH docs AS (
            INSERT INTO documents (path, body, source_type, agent, scope)
            SELECT 'n/' || gen_random_uuid() || '.md', 'x', 'note', 'admin', '90-inbox'
            FROM generate_series(1, $1::int)
            RETURNING id
        )
        INSERT INTO embedding_jobs (doc_id, status, created_at, updated_at)
        SELECT id, $2, now() - $3::text::interval, now() - $3::text::interval FROM docs
        """,
        count, status, age,
    )


@pytest.mark.parametrize(
    ("jobs", "status"),
    [
        pytest.param([], "pass", id="empty"),
        pytest.param([(3, "pending", "20 seconds")], "pass", id="just-saved"),
        pytest.param([(5, "completed", "3 days")], "pass", id="all-done"),
        pytest.param(
            [(2, "pending", "2 hours"), (1, "completed", "10 seconds")], "pass", id="long-import",
        ),
        pytest.param(
            [(2, "pending", "2 hours"), (1, "completed", "3 hours")], "fail", id="stuck",
        ),
        pytest.param([(1, "pending", "2 hours")], "fail", id="never-worked"),
        pytest.param([(1, "failed", "1 minute")], "warn", id="failed-jobs"),
        pytest.param([(101, "pending", "20 seconds")], "warn", id="backlog"),
        pytest.param([(1001, "pending", "20 seconds")], "fail", id="huge-backlog"),
    ],
)
async def test_embedding_queue(
    queue: asyncpg.Connection, jobs: list[tuple[int, str, str]], status: str
) -> None:
    for count, state, age in jobs:
        await _jobs(queue, count, state, age)

    result = await doc.check_embedding_queue_depth(queue)

    assert result.status == status, result.message


async def test_embedding_queue_that_cannot_be_read_fails(queue: asyncpg.Connection) -> None:
    await queue.execute("ALTER TABLE embedding_jobs RENAME TO gone")

    result = await doc.check_embedding_queue_depth(queue)

    assert result.status == "fail"


async def test_livez_401_means_the_service_is_alive(port_401: int) -> None:
    result = await doc.check_mcp_livez([port_401])

    assert result.status == "pass", result.message


async def test_livez_stopped_service_fails(port_401: int) -> None:
    result = await doc.check_mcp_livez([port_401, _closed_port()])

    assert result.status == "fail"
    assert "ConnectError" in result.message


async def test_livez_service_without_its_database_fails(port_503: int) -> None:
    result = await doc.check_mcp_livez([port_503])

    assert result.status == "fail"
    assert "HTTP503" in result.message


@pytest.mark.parametrize(
    ("files", "status"),
    [
        (("model.onnx", "model.onnx_data"), "pass"),
        (("model.onnx",), "warn"),
        ((), "warn"),
    ],
)
def test_fastembed_cache_is_the_one_the_services_use(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, files: tuple[str, ...], status: str
) -> None:
    monkeypatch.setenv("FASTEMBED_CACHE_PATH", str(tmp_path))
    _download_model(tmp_path, files)

    result = doc.check_fastembed_cache(MODEL)

    assert result.status == status, result.message
    assert str(tmp_path) in result.message


@pytest.mark.parametrize(
    ("script", "status"),
    [
        ('echo "no crontab for gbrain" >&2; exit 1', "skip"),
        ('echo "0 3 * * * /usr/local/bin/other-job"', "skip"),
        ('echo "* * * * * bash $HOME/inbox-agent/scripts/compile.sh"', "warn"),
        ('echo "you (gbrain) are not allowed to use this program" >&2; exit 1', "warn"),
    ],
)
def test_cron_is_only_judged_where_gbrain_uses_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, script: str, status: str
) -> None:
    _fake_program(tmp_path, "crontab", script)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")

    result = doc.check_cron()

    assert result.status == status, result.message


async def test_no_client_mcp_json_on_a_server_is_not_a_warning(
    tmp_path: Path,
) -> None:
    result = await doc.check_bearer_mapping(None, tmp_path / ".mcp.json", "", required=False)

    assert result.status == "skip", result.message


if __name__ == "__main__":  # pragma: no cover
    sys.exit(pytest.main([__file__]))
