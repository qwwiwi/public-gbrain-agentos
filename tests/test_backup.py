"""``scripts/backup.sh`` against a real Postgres: a copy, then the way back.

The script is given to bash on stdin, as docs/upgrading.md does over ssh. Only
``sudo``, ``id`` and ``systemctl`` are replaced: the tests do not run as root.
"""
from __future__ import annotations

import re
import shutil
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

    def restore(self, copy: Path) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", str(copy / "restore.sh")], env=self.env, cwd=self.root,
            stdin=subprocess.DEVNULL, capture_output=True, encoding="utf-8", timeout=60,
        )

    def stub(self, name: str, body: str) -> None:
        """Put a program in front of the real one; $REAL in the body is its path."""
        real = shutil.which(name, path=self.env["PATH"].split(":", 1)[1])
        (self.stubs / name).write_text(f'#!/bin/bash\nREAL="{real}"\n{body}\n', encoding="utf-8")
        (self.stubs / name).chmod(0o755)

    def spoil(self) -> None:
        """Changes made after the copy: what the server is like before a restore."""
        self.sql("UPDATE delivery_outbox SET task_id = 'after'")
        self.note.write_text("spoiled\n", encoding="utf-8")
        (self.vault / "30-decisions" / "newer.md").write_text("newer\n", encoding="utf-8")
        (self.install / "secrets" / "admin.token").write_text("other\n", encoding="utf-8")
        (self.install / "VERSION").write_text("0.2.0\n", encoding="utf-8")
        with self.settings.open("a", encoding="utf-8") as file:
            file.write("MY_KEY=changed\n")

    def state(self) -> dict[str, object]:
        """The database and every file, with its mode. Equal: nothing changed."""
        own = {self.copies, self.stubs, self.root / "calls", self.root / "systemctl"}
        files: dict[str, object] = {}
        for path in sorted(self.root.rglob("*")):
            if own.isdisjoint({path, *path.parents}):
                mode = oct(path.stat().st_mode)
                content = path.read_text(encoding="utf-8") if path.is_file() else ""
                files[str(path.relative_to(self.root))] = (mode, content)
        files["databases"] = self.databases()
        files["message"] = self.sql("SELECT task_id FROM delivery_outbox")
        return files

    def services(self) -> list[str]:
        """What systemctl was told to do, in order."""
        log = self.root / "systemctl"
        return [line.split()[0] for line in log.read_text().splitlines()] if log.exists() else []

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


def _kept_files(server: Server, output: str) -> Path:
    """The folder with the previous files: the output names it."""
    (kept,) = server.root.rglob(".gbrain_before_*")
    assert str(kept) in output
    return kept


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

    back = server.restore(copy)

    assert back.returncode == 0, back.stderr
    assert server.sql("SELECT task_id FROM delivery_outbox") == "before"
    owner = "SELECT pg_get_userbyid(datdba) FROM pg_database WHERE datname = current_database()"
    assert server.sql(owner) == "gbrain"
    assert server.sql("SET ROLE gbrain; SELECT count(*) FROM agent_tokens") == "0"
    assert server.note.read_text(encoding="utf-8") == "first\n"
    # The notes are those of the copy, as the database is. The others are kept.
    assert not newer.exists()
    kept_files = _kept_files(server, back.stdout)
    assert (kept_files / str(newer)[1:]).read_text(encoding="utf-8") == "newer\n"
    assert (kept_files / str(server.note)[1:]).read_text(encoding="utf-8") == "spoiled\n"
    assert "broken" in (kept_files / str(server.settings)[1:]).read_text(encoding="utf-8")
    assert kept_files.stat().st_mode & 0o077 == 0
    assert (server.install / "secrets" / "admin.token").exists()
    assert "broken" not in server.settings.read_text(encoding="utf-8")
    assert "stop gbrain-recall-mcp.service" in (server.root / "systemctl").read_text(encoding="utf-8")
    # The database as it was is kept under another name, and the page says which.
    (kept,) = {name for name in server.databases() if name.startswith(f"{DATABASE}_before_")}
    assert server.sql("SELECT task_id FROM delivery_outbox", kept) == "after"
    assert kept in back.stdout


@pytest.mark.parametrize(
    "problem", ["dump-cut", "files-cut", "extraction-stops", "extraction-spoils", "no-space"]
)
def test_restore_that_cannot_prepare_touches_nothing(server: Server, problem: str) -> None:
    copy = _copy(server.backup())
    server.spoil()
    before = server.state()
    if problem == "dump-cut":
        (copy / "database.dump").write_bytes((copy / "database.dump").read_bytes()[:-1])
    elif problem == "files-cut":
        (copy / "files.tar.gz").write_bytes((copy / "files.tar.gz").read_bytes()[:-20])
    elif problem == "no-space":
        server.stub("df", "echo Avail; echo 3")
    else:
        # Everything is unpacked, then one note is cut short: a full disk. The
        # second time tar does not notice.
        server.stub("tar", f"""
"$REAL" "$@" || exit
[[ $1 == -x* ]] || exit 0
while [ "$1" != -C ]; do shift; done
find "$2" -path '*{server.note.name}' -exec truncate -s 2 {{}} +
[ {problem} = extraction-spoils ] || {{ echo 'No space left on device' >&2; exit 2; }}""")

    back = server.restore(copy)

    assert back.returncode != 0
    assert "Nothing was changed" in back.stderr
    assert "Restored: " not in back.stdout
    assert server.state() == before
    assert server.services() == []
    if problem == "no-space":
        assert "free space" in back.stderr


# Every rename of a file goes through one program. $n is the number of the call.
COUNT = 'n=$(($(cat "$HOME/calls" 2>/dev/null || echo 0) + 1)); echo "$n" > "$HOME/calls"\n'
RENAMES = 10  # five files and folders: the old one away, the new one in


@pytest.mark.parametrize("failing", range(1, RENAMES + 1))
def test_failure_in_the_middle_of_the_swap_puts_everything_back(
    server: Server, failing: int
) -> None:
    copy = _copy(server.backup())
    server.spoil()
    before = server.state()
    server.stub("perl", COUNT + f'[ "$n" != {failing} ] || {{ echo "broken disk" >&2; exit 1; }}\nexec "$REAL" "$@"')

    back = server.restore(copy)

    assert back.returncode != 0
    assert "Everything was put back" in back.stderr
    assert server.state() == before
    assert server.services() == ["stop", "start"]


def test_failure_between_the_files_and_the_database_puts_everything_back(server: Server) -> None:
    copy = _copy(server.backup())
    server.spoil()
    before = server.state()
    # Somebody looks into the database: it cannot be renamed.
    with subprocess.Popen(
        ["psql", "-qtA", "-d", DATABASE], env=server.env, encoding="utf-8",
        stdin=subprocess.PIPE, stdout=subprocess.PIPE,
    ) as reader:
        assert reader.stdin is not None and reader.stdout is not None
        reader.stdin.write("SELECT 1;\n")
        reader.stdin.flush()
        assert reader.stdout.readline() == "1\n"
        back = server.restore(copy)
        reader.stdin.close()

    assert back.returncode != 0
    assert "Everything was put back" in back.stderr
    assert server.state() == before
    assert server.services() == ["stop", "start"]


def _assert_restored(server: Server, output: str) -> None:
    assert "Restored: " in output
    assert server.sql("SELECT task_id FROM delivery_outbox") == "before"
    assert server.note.read_text(encoding="utf-8") == "first\n"
    assert not (server.vault / "30-decisions" / "newer.md").exists()
    assert (server.install / "VERSION").read_text(encoding="utf-8") == "0.1.9\n"
    assert (server.install / "secrets" / "admin.token").read_text(encoding="utf-8") == "token\n"
    assert "changed" not in server.settings.read_text(encoding="utf-8")
    # The previous version is whole too.
    (database,) = server.databases() - {"postgres", "template0", "template1", DATABASE}
    assert database in output
    assert server.sql("SELECT task_id FROM delivery_outbox", database) == "after"
    kept = _kept_files(server, output)
    for path, content in (
        (server.note, "spoiled\n"), (server.note.with_name("newer.md"), "newer\n"),
        (server.install / "VERSION", "0.2.0\n"),
        (server.install / "secrets" / "admin.token", "other\n"),
    ):
        assert (kept / str(path)[1:]).read_text(encoding="utf-8") == content
    assert "changed" in (kept / str(server.settings)[1:]).read_text(encoding="utf-8")
    assert not list(server.root.rglob(".gbrain_restoring"))
    assert [path.name for path in server.copies.iterdir() if path.is_file()] == []


KILLS = [
    pytest.param("perl", 'kill -9 "$PPID"', id="before-the-files"),
    *(pytest.param("perl", COUNT + f'"$REAL" "$@"; code=$?; [ "$n" != {n} ] || kill -9 "$PPID"; exit "$code"', id=f"after-rename-{n}")
      for n in range(1, RENAMES + 1)),
    pytest.param("psql", '"$REAL" "$@"; code=$?; [[ "$*" != *old=* ]] || kill -9 "$PPID"; exit "$code"', id="after-the-database"),
    pytest.param("psql", '[[ "$*" != *old=* ]] || { kill -9 "$PPID"; exit 1; }; exec "$REAL" "$@"', id="before-the-database"),
    pytest.param("pg_restore", 'kill -9 "$PPID"', id="while-preparing"),
]


@pytest.mark.parametrize(("program", "body"), KILLS)
def test_killed_restore_is_finished_by_the_same_command(
    server: Server, program: str, body: str
) -> None:
    copy = _copy(server.backup())
    server.spoil()
    server.stub(program, body)

    killed = server.restore(copy)

    assert killed.returncode == -9
    # Said in advance: a killed script cannot say anything.
    assert "run the same command again" in killed.stdout
    (server.stubs / program).unlink()
    again = server.restore(copy)
    assert again.returncode == 0, again.stderr
    _assert_restored(server, again.stdout)


@pytest.mark.parametrize("killed_at", [1, 2, 3, RENAMES])
def test_second_try_that_fails_still_puts_the_old_state_back(
    server: Server, killed_at: int
) -> None:
    copy = _copy(server.backup())
    server.spoil()
    before = server.state()
    server.stub("perl", COUNT + f'"$REAL" "$@"; code=$?; [ "$n" != {killed_at} ] || kill -9 "$PPID"; exit "$code"')
    assert server.restore(copy).returncode == -9
    (server.stubs / "perl").unlink()
    server.stub("df", "echo Avail; echo 3")

    again = server.restore(copy)

    assert again.returncode != 0
    assert server.state() == before
    assert server.services() == ["stop", "start"]


def test_interrupted_restore_is_undone_from_another_copy_too(server: Server) -> None:
    """Such as one downloaded and put into another folder."""
    copy = _copy(server.backup())
    other = Path(shutil.copytree(copy, server.copies / "other"))
    server.spoil()
    server.stub("perl", COUNT + '[ "$n" != 4 ] || kill -9 "$PPID"\nexec "$REAL" "$@"')
    assert server.restore(copy).returncode == -9
    (server.stubs / "perl").unlink()

    again = server.restore(other)

    assert again.returncode == 0, again.stderr
    _assert_restored(server, again.stdout)


@pytest.mark.parametrize("signal", ["HUP", "TERM", "INT"])
def test_lost_connection_does_not_stop_the_swap_halfway(server: Server, signal: str) -> None:
    copy = _copy(server.backup())
    server.spoil()
    server.stub("perl", COUNT + f'[ "$n" != 3 ] || kill -{signal} "$PPID"\nexec "$REAL" "$@"')

    back = server.restore(copy)

    assert back.returncode == 0, back.stderr
    _assert_restored(server, back.stdout)


def test_stop_before_the_swap_leaves_everything(server: Server) -> None:
    copy = _copy(server.backup())
    server.spoil()
    before = server.state()
    server.stub("pg_restore", 'kill -TERM "$PPID"; exec "$REAL" "$@"')

    back = server.restore(copy)

    assert back.returncode != 0
    assert "Nothing was changed" in back.stderr
    assert server.state() == before


@pytest.mark.parametrize("without_role", [False, True], ids=["database", "database-and-role"])
def test_restore_on_a_server_without_the_database(server: Server, without_role: bool) -> None:
    """A new server: the installer made a database with the default name, or none."""
    copy = _copy(server.backup())
    server.sql(f'DROP DATABASE "{DATABASE}"', "postgres")
    if without_role:
        server.sql("DROP ROLE gbrain", "postgres")
    for folder in (server.install, server.etc, server.vault):
        shutil.rmtree(folder)

    back = server.restore(copy)

    assert back.returncode == 0, back.stderr
    assert server.sql("SELECT task_id FROM delivery_outbox") == "before"
    assert server.databases() == {"postgres", "template0", "template1", DATABASE}
    assert server.sql("SET ROLE gbrain; SELECT count(*) FROM agent_tokens") == "0"
    assert server.sql("SELECT rolcanlogin FROM pg_roles WHERE rolname = 'gbrain'", "postgres") == (
        "t" if without_role else "f"
    )
    assert server.note.read_text(encoding="utf-8") == "first\n"
    assert "_before_" not in back.stdout


def test_failed_restore_without_the_database_leaves_none(server: Server) -> None:
    copy = _copy(server.backup())
    server.sql(f'DROP DATABASE "{DATABASE}"', "postgres")
    server.sql("DROP ROLE gbrain", "postgres")
    (copy / "database.dump").write_bytes((copy / "database.dump").read_bytes()[:-1])

    back = server.restore(copy)

    assert "Nothing was changed" in back.stderr
    assert server.databases() == {"postgres", "template0", "template1"}
    assert server.sql("SELECT count(*) FROM pg_roles WHERE rolname = 'gbrain'", "postgres") == "0"


def test_restored_files_keep_their_modes(server: Server) -> None:
    modes = {
        server.vault: 0o2750, server.note.parent: 0o775, server.note: 0o664,
        server.install / "secrets": 0o700, server.install / "secrets" / "admin.token": 0o600,
        server.settings: 0o600, server.etc: 0o710, server.install / "VERSION": 0o644,
    }
    for path, mode in modes.items():
        path.chmod(mode)
    copy = _copy(server.backup())
    for path in reversed(modes):
        path.chmod(0o755 if path.is_dir() else 0o666)

    assert server.restore(copy).returncode == 0

    assert {path: path.stat().st_mode & 0o7777 for path in modes} == modes


@pytest.mark.parametrize("fails", [False, True], ids=["restored", "put-back"])
def test_vault_on_its_own_disk(server: Server, fails: bool) -> None:
    """A mounted folder cannot be renamed: what is inside it is swapped."""
    copy = _copy(server.backup())
    server.spoil()
    (server.vault / "made later").mkdir()
    (server.vault / ".hidden").write_text("later\n", encoding="utf-8")
    before = server.state()
    inode = server.vault.stat().st_ino
    server.stub("mountpoint", f'[ "${{@: -1}}" = "{server.vault}" ]')
    if fails:
        server.stub("perl", COUNT + '[ "$n" != 4 ] || exit 1\nexec "$REAL" "$@"')

    back = server.restore(copy)

    assert server.vault.stat().st_ino == inode
    if fails:
        assert "Everything was put back" in back.stderr
        assert server.state() == before
        return
    assert back.returncode == 0, back.stderr
    assert server.note.read_text(encoding="utf-8") == "first\n"
    (kept,) = server.vault.glob(".gbrain_before_*")
    assert str(kept) in back.stdout
    assert {path.name for path in server.vault.iterdir()} == {"30-decisions", kept.name}
    assert (kept / str(server.vault)[1:] / ".hidden").read_text(encoding="utf-8") == "later\n"
    assert (kept / str(server.note)[1:]).read_text(encoding="utf-8") == "spoiled\n"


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


OTHERS = {"postgres", "template0", "template1"}
# The temporary database had this name once. It may belong to somebody else.
FOREIGN = f"{DATABASE}_restoring"


def _temporary(server: Server) -> set[str]:
    return server.databases() - OTHERS - {DATABASE, FOREIGN}


def _make_foreign(server: Server) -> None:
    server.sql(f'CREATE DATABASE "{FOREIGN}"', "postgres")
    server.sql("CREATE TABLE theirs (x int); INSERT INTO theirs VALUES (7)", FOREIGN)


def _cut(path: Path, by: int) -> None:
    path.write_bytes(path.read_bytes()[:-by])


@pytest.mark.parametrize("problem", ["", "files.tar.gz", "database.dump"])
def test_database_with_the_old_temporary_name_is_left_alone(server: Server, problem: str) -> None:
    copy = _copy(server.backup())
    _make_foreign(server)
    if problem:
        _cut(copy / problem, 20)

    back = server.restore(copy)

    assert (back.returncode == 0) == (not problem), back.stderr
    assert server.sql("SELECT x FROM theirs", FOREIGN) == "7"
    assert _temporary(server) == ({n for n in server.databases() if "_before_" in n})


def test_temporary_database_of_a_killed_restore_is_removed_by_the_next(server: Server) -> None:
    copy = _copy(server.backup())
    _make_foreign(server)
    server.stub("pg_restore", 'kill -9 "$PPID"')
    journal = server.copies / "restore.unfinished"

    assert server.restore(copy).returncode == -9
    (first,) = _temporary(server)
    assert first in journal.read_text(encoding="utf-8")
    assert server.restore(copy).returncode == -9
    (second,) = _temporary(server)  # the first one is gone
    assert second != first  # a name of its own for every run

    (server.stubs / "pg_restore").unlink()
    again = server.restore(copy)

    assert again.returncode == 0, again.stderr
    assert {n for n in _temporary(server) if "_before_" not in n} == set()
    assert server.sql("SELECT x FROM theirs", FOREIGN) == "7"


def test_damaged_copy_drops_nothing_not_even_a_leftover(server: Server) -> None:
    copy = _copy(server.backup())
    damaged = Path(shutil.copytree(copy, server.copies / "damaged"))
    _cut(damaged / "files.tar.gz", 20)
    server.stub("pg_restore", 'kill -9 "$PPID"')
    assert server.restore(copy).returncode == -9
    (server.stubs / "pg_restore").unlink()
    (leftover,) = _temporary(server)

    assert "files.tar.gz is damaged" in server.restore(damaged).stderr

    assert _temporary(server) == {leftover}
    # Still written down: the next good run removes it.
    assert server.restore(copy).returncode == 0
    assert leftover not in server.databases()


def test_temporary_database_that_could_not_be_dropped_is_dropped_later(server: Server) -> None:
    copy = _copy(server.backup())
    server.stub("pg_restore", "exit 1")
    server.stub("dropdb", "echo 'no answer' >&2; exit 1")

    assert "Nothing was changed" in server.restore(copy).stderr

    (leftover,) = _temporary(server)
    (server.stubs / "pg_restore").unlink()
    (server.stubs / "dropdb").unlink()
    again = server.restore(copy)
    assert again.returncode == 0, again.stderr
    assert leftover not in server.databases()


@pytest.mark.parametrize("rollback", ["by-the-next-run", "by-the-failed-run"])
def test_cut_off_clean_up_after_a_rollback_is_recovered(server: Server, rollback: str) -> None:
    copy = _copy(server.backup())
    server.spoil()
    swap = '[ "$n" != 4 ] || kill -9 "$PPID"' if rollback == "by-the-next-run" else '[ "$n" != 4 ] || exit 1'
    server.stub("perl", COUNT + swap + '\nexec "$REAL" "$@"')
    # The first removal of the unpacked files after the swap began, then the end.
    server.stub("rm", '''"$REAL" "$@"; code=$?
[[ "$*" != *.gbrain_restoring* || ! -f "$HOME/calls" ]] || kill -9 "$PPID"
exit "$code"''')
    first = server.restore(copy)
    if rollback == "by-the-next-run":
        assert first.returncode == -9
        (server.stubs / "perl").unlink()
        assert server.restore(copy).returncode == -9
    else:
        assert first.returncode == -9
        (server.stubs / "perl").unlink()
    (server.stubs / "rm").unlink()

    again = server.restore(copy)

    assert again.returncode == 0, again.stderr
    _assert_restored(server, again.stdout)


def test_cut_off_retry_is_not_taken_for_a_finished_restore(server: Server) -> None:
    copy = _copy(server.backup())
    server.spoil()
    server.stub("perl", COUNT + '[ "$n" != 4 ] || kill -9 "$PPID"\nexec "$REAL" "$@"')
    assert server.restore(copy).returncode == -9
    (server.stubs / "perl").unlink()
    # The second run puts the files back and is cut off while it unpacks.
    server.stub("tar", '[[ $1 != -x* ]] || { kill -9 "$PPID"; exit 1; }\nexec "$REAL" "$@"')
    assert server.restore(copy).returncode == -9
    (server.stubs / "tar").unlink()

    again = server.restore(copy)

    assert again.returncode == 0, again.stderr
    _assert_restored(server, again.stdout)


@pytest.mark.parametrize("new_server", [False, True], ids=["same-server", "new-server"])
def test_rights_on_the_database_come_back(server: Server, new_server: bool) -> None:
    role = "my monitor"
    server.sql(
        f'DO $$ BEGIN CREATE ROLE "{role}"; EXCEPTION WHEN duplicate_object THEN END $$', "postgres"
    )
    server.sql(
        f'REVOKE CONNECT, TEMPORARY ON DATABASE "{DATABASE}" FROM PUBLIC;'
        f'GRANT CONNECT ON DATABASE "{DATABASE}" TO "{role}" WITH GRANT OPTION', "postgres"
    )
    copy = _copy(server.backup())
    if new_server:  # no database, and nobody has made the other role yet
        server.sql(f'DROP DATABASE "{DATABASE}"', "postgres")
        server.sql(f'DROP ROLE "{role}"', "postgres")

    back = server.restore(copy)

    assert back.returncode == 0, back.stderr
    public = " , ".join(
        f"has_database_privilege('public', '{DATABASE}', '{right}')"
        for right in ("CONNECT", "TEMPORARY")
    )
    assert server.sql(f"SELECT {public}", "postgres") == "f|f"
    if not new_server:
        kept = f"SELECT has_database_privilege('{role}', '{DATABASE}', 'CONNECT WITH GRANT OPTION')"
        assert server.sql(kept, "postgres") == "t"


def test_rollback_goes_on_when_the_journal_cannot_be_written(server: Server) -> None:
    """A full disk: the journal is removed, which says the same as writing "undone"."""
    copy = _copy(server.backup())
    server.spoil()
    before = server.state()
    server.stub("perl", COUNT + '[ "$n" != 4 ] || exit 1\nexec "$REAL" "$@"')
    server.stub("mv", '[ ! -f "$HOME/calls" ] || exit 1\nexec "$REAL" "$@"')

    back = server.restore(copy)

    assert "Everything was put back" in back.stderr, back.stderr
    assert server.state() == before
    assert server.services() == ["stop", "start"]
    assert not (server.copies / "restore.unfinished").exists()
    assert _temporary(server) == set()
