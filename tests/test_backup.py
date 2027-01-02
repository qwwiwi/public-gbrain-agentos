"""``scripts/backup.sh`` against a real Postgres: a copy, then the way back.

The script is given to bash on stdin, as docs/upgrading.md does over ssh. Only
``sudo``, ``id`` and ``systemctl`` are replaced: the tests do not run as root.
"""
from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / "scripts" / "backup.sh"
DATABASE = "my-brain"


class Server:
    """An installed gbrain with its own database name and vault folder."""

    def __init__(self, root: Path, postgres: dict[str, str]) -> None:
        self.install, self.etc, self.copies = root / "opt", root / "etc", root / "copies"
        self.vault = root / "мои заметки"
        for folder in (self.install / "secrets", self.etc, self.vault / "30-decisions"):
            folder.mkdir(parents=True)
        self.note = self.vault / "30-decisions" / "идея.md"
        self.note.write_text("first\n", encoding="utf-8")
        (self.install / "VERSION").write_text("0.1.9\n", encoding="utf-8")
        (self.install / "secrets" / "admin.token").write_text("token\n", encoding="utf-8")
        # The services read secrets.env; the other file is out of date.
        (self.install / ".env").write_text("PG_DATABASE=stale\nMY_KEY=1\n", encoding="utf-8")
        self.settings = self.etc / "secrets.env"
        self.settings.write_text(
            f'PG_HOST={postgres["PGHOST"]}\nPG_PORT=5432\nPG_DATABASE="{DATABASE}"\n'
            f"PG_USER=gbrain\nVAULT_ROOT={self.vault}\n",
            encoding="utf-8",
        )
        stubs = root / "bin"
        stubs.mkdir()
        for name, body in {
            "sudo": '[ "$1" = -u ] && shift 2; exec "$@"',
            "id": "echo 0",
            "systemctl": (
                '[ "$1" = list-units ] && { echo "gbrain-recall-mcp.service loaded active"; exit; }\n'
                f'echo "$*" >> "{root}/systemctl"'
            ),
        }.items():
            (stubs / name).write_text(f"#!/bin/bash\n{body}\n", encoding="utf-8")
            (stubs / name).chmod(0o755)
        self.stubs, self.root = stubs, root
        self.env = {
            **postgres, "PATH": f"{stubs}:{postgres['PATH']}", "HOME": str(root), "LANG": "C.UTF-8",
            "INSTALL_DIR": str(self.install), "ETC_DIR": str(self.etc),
            "BACKUP_DIR": str(self.copies),
        }

    def sql(self, query: str, database: str = DATABASE) -> str:
        done = subprocess.run(
            ["psql", "-v", "ON_ERROR_STOP=1", "-qtA", "-d", database], input=query,
            env=self.env, capture_output=True, encoding="utf-8", timeout=30,
        )
        assert done.returncode == 0, done.stderr
        return done.stdout.strip()

    def backup(self, **env: str) -> subprocess.CompletedProcess[str]:
        # The way back unpacks into /: keep it away from the real folder.
        script = SCRIPT.read_text(encoding="utf-8").replace("/etc/caddy", str(self.root / "caddy"))
        return subprocess.run(
            ["bash", "-s"], input=script, env={**self.env, **env},
            cwd=self.root, capture_output=True, encoding="utf-8", timeout=60,
        )

    def databases(self) -> set[str]:
        return set(self.sql("SELECT datname FROM pg_database", "postgres").splitlines())


@pytest.fixture
def server(tmp_path: Path, postgres: dict[str, str]) -> Server:
    server = Server(tmp_path, postgres)
    for name in server.databases() - {"postgres", "template0", "template1"}:
        server.sql(f'DROP DATABASE "{name}"', "postgres")
    server.sql(
        "DO $$ BEGIN CREATE ROLE gbrain; EXCEPTION WHEN duplicate_object THEN END $$", "postgres"
    )
    server.sql(f'CREATE DATABASE "{DATABASE}" OWNER gbrain', "postgres")
    if server.sql("SELECT count(*) FROM pg_available_extensions WHERE name = 'vector'") == "0":
        pytest.skip("pgvector is not installed")
    server.sql("CREATE EXTENSION vector")
    for migration in sorted((REPO_ROOT / "migrations").glob("*.sql")):
        server.sql(migration.read_text(encoding="utf-8"))
    server.sql(
        "INSERT INTO delivery_outbox (task_id, from_agent, to_agent, payload)"
        " VALUES ('before', 'a', 'b', '{}')"
    )
    return server


def _copy(done: subprocess.CompletedProcess[str]) -> Path:
    assert done.returncode == 0, done.stderr
    found = re.search(r"^The copy is ready and checked: (.+)$", done.stdout, re.MULTILINE)
    assert found is not None, done.stdout
    return Path(found.group(1))


def test_copy_brings_back_the_database_and_the_files(server: Server) -> None:
    done = server.backup()
    copy = _copy(done)

    assert copy.parent == server.copies
    assert copy.stat().st_mode & 0o077 == 0
    assert all(path.stat().st_mode & 0o077 == 0 for path in copy.iterdir())
    assert DATABASE in done.stdout and str(server.vault) in done.stdout

    # Something goes wrong after the copy was made.
    server.sql("UPDATE delivery_outbox SET task_id = 'after'")
    server.note.write_text("spoiled\n", encoding="utf-8")
    newer = server.vault / "30-decisions" / "newer.md"
    newer.write_text("newer\n", encoding="utf-8")
    (server.install / "secrets" / "admin.token").unlink()
    server.settings.write_text(server.settings.read_text() + "PG_USER=broken\n", encoding="utf-8")

    back = subprocess.run(
        ["bash", str(copy / "restore.sh")], env=server.env, cwd=server.root,
        stdin=subprocess.DEVNULL, capture_output=True, encoding="utf-8", timeout=60,
    )

    assert back.returncode == 0, back.stderr
    assert server.sql("SELECT task_id FROM delivery_outbox") == "before"
    owner = "SELECT pg_get_userbyid(datdba) FROM pg_database WHERE datname = current_database()"
    assert server.sql(owner) == "gbrain"
    assert server.sql("SET ROLE gbrain; SELECT count(*) FROM agent_tokens") == "0"
    assert server.note.read_text(encoding="utf-8") == "first\n"
    assert newer.exists()
    assert (server.install / "secrets" / "admin.token").exists()
    assert "broken" not in server.settings.read_text(encoding="utf-8")
    assert "stop gbrain-recall-mcp.service" in (server.root / "systemctl").read_text(encoding="utf-8")
    # The database as it was is kept under another name, and the page says which.
    (kept,) = {name for name in server.databases() if name.startswith(f"{DATABASE}_before_")}
    assert server.sql("SELECT task_id FROM delivery_outbox", kept) == "after"
    assert kept in back.stdout


def test_restore_that_fails_leaves_the_server_as_it_was(server: Server) -> None:
    copy = _copy(server.backup())
    dump = copy / "database.dump"
    dump.write_bytes(dump.read_bytes()[:-1])
    server.note.write_text("current\n", encoding="utf-8")

    back = subprocess.run(
        ["bash", str(copy / "restore.sh")], env=server.env, capture_output=True,
        encoding="utf-8", timeout=60,
    )

    assert back.returncode != 0
    assert "Nothing was changed" in back.stderr
    assert server.databases() == {"postgres", "template0", "template1", DATABASE}
    assert server.note.read_text(encoding="utf-8") == "current\n"
    assert not (server.root / "systemctl").exists()


@pytest.mark.parametrize(
    "problem",
    ["no-database", "dump-stops", "dump-cut", "no-vault", "no-settings", "remote-database",
     "not-root", "unreadable-note", "no-place"],
)
def test_failed_copy_is_not_taken_for_a_good_one(server: Server, problem: str) -> None:
    def stub(name: str, body: str) -> None:
        (server.stubs / name).write_text(f"#!/bin/bash\n{body}\n", encoding="utf-8")
        (server.stubs / name).chmod(0o755)

    real = next(
        Path(folder) / "pg_dump" for folder in server.env["PATH"].split(":")
        if (Path(folder) / "pg_dump").exists()
    )
    said = {
        "no-database": DATABASE, "dump-stops": DATABASE, "dump-cut": "damaged",
        "no-vault": "notes", "no-settings": "settings", "remote-database": "db.example.com",
        "not-root": "sudo", "unreadable-note": "files", "no-place": "copies",
    }[problem]
    if problem == "no-database":
        server.sql(f'DROP DATABASE "{DATABASE}"', "postgres")
    elif problem == "dump-stops":
        stub("pg_dump", "echo part; echo 'disk is full' >&2; exit 1")
    elif problem == "dump-cut":  # with the code of success
        stub("pg_dump", f'"{real}" "$@" | head -c -1; exit 0')
    elif problem == "no-vault":
        server.vault.rename(server.root / "moved")
    elif problem == "no-settings":
        server.settings.unlink()
        (server.install / ".env").unlink()
    elif problem == "remote-database":
        server.settings.write_text("PG_HOST=db.example.com\n", encoding="utf-8")
    elif problem == "not-root":
        stub("id", "echo 1000")
    elif problem == "no-place":
        server.copies.write_text("a file, not a folder", encoding="utf-8")
    else:
        server.note.chmod(0)

    done = server.backup()

    assert done.returncode != 0
    assert "NO COPY WAS MADE" in done.stderr and said in done.stderr, done.stderr
    assert "ready" not in done.stdout
    assert not server.copies.is_dir() or list(server.copies.iterdir()) == []


def test_settings_are_read_the_way_the_installer_reads_them() -> None:
    """backup.sh travels alone over ssh, so it has its own copy of the readers."""
    def reader(script: str, name: str) -> str:
        text = (REPO_ROOT / "scripts" / script).read_text(encoding="utf-8")
        start = text.index(f"\n{name}() {{")
        return text[start : text.index("\n}\n", start)]

    for name in ("saved_env", "dotenv_value"):
        assert reader("backup.sh", name) == reader("install.sh", name)


def test_guides_use_the_script_and_not_a_bare_dump() -> None:
    command = "'sudo bash -s' < scripts/backup.sh"
    for guide in ("upgrading.md", "setup.md"):
        text = (REPO_ROOT / "docs" / guide).read_text(encoding="utf-8")
        assert command in text, guide
        assert not re.search(r"pg_dump[^`\n]*\|", text), guide
