"""The ingest worker against a real queue: every edit is indexed, nothing stops it.

Starts a throwaway Postgres (skipped when the server binaries or pgvector are not
installed), writes notes with the functions memory-mcp itself uses, and runs the
worker as a separate process. Only the embedding model is a stand-in.
"""
from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest

asyncpg = pytest.importorskip("asyncpg")

from services.memory_mcp.tools import _queue_embedding, _upsert_document  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parent.parent

# Stands in for the real model. A chunk with "poison" always fails, one with
# "slow" takes a moment, and a file named in FAIL_WHILE makes everything fail.
FAKE_FASTEMBED = """
import os, time

class _Vector(list):
    def tolist(self):
        return list(self)

class TextEmbedding:
    def __init__(self, *args, **kwargs):
        pass

    def embed(self, texts):
        flag = os.environ.get("FAIL_WHILE")
        for text in texts:
            if "poison" in text or (flag and os.path.exists(flag)):
                raise RuntimeError("cannot embed this")
            if "slow" in text:
                open(os.environ["SLOW_MARK"], "w").close()
                time.sleep(1)
            yield _Vector([0.5] * 1024)
"""

START_WORKER = """
import services.ingest_worker.worker as worker
worker.POLL_SLEEP_SEC = 0.05
worker.RETRY_FAILED_AFTER_SEC = 1
worker.main()
"""


def _pg_bin(name: str) -> str | None:
    found = shutil.which(name)
    if found:
        return found
    candidates = sorted(Path("/usr/lib/postgresql").glob(f"*/bin/{name}"))
    return str(candidates[-1]) if candidates else None


@pytest.fixture(scope="module")
def postgres() -> Iterator[str]:
    """A private cluster listening on a unix socket only; yields its directory."""
    initdb, pg_ctl, psql = (_pg_bin(n) for n in ("initdb", "pg_ctl", "psql"))
    if not (initdb and pg_ctl and psql):
        pytest.skip("PostgreSQL server binaries not installed")
    root = Path(tempfile.mkdtemp(prefix="pg-"))
    data = root / "data"

    def run(*command: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(command, capture_output=True, encoding="utf-8", timeout=60)

    try:
        done = run(initdb, "-D", str(data), "-U", "gbrain", "-A", "trust", "-E", "UTF8")
        assert done.returncode == 0, done.stderr
        done = run(
            pg_ctl, "-D", str(data), "-w", "-l", str(root / "log"),
            "-o", f"-k {root} -c listen_addresses='' -c timezone=America/New_York",
            "start",
        )
        assert done.returncode == 0, done.stderr
        try:
            for name in ("001_initial_schema.sql", "002_indexes.sql"):
                done = run(
                    psql, "-h", str(root), "-U", "gbrain", "-d", "postgres",
                    "-v", "ON_ERROR_STOP=1", "-f", str(REPO_ROOT / "migrations" / name),
                )
                if "vector" in done.stderr and "not available" in done.stderr:
                    pytest.skip("pgvector not installed")
                assert done.returncode == 0, done.stderr
            yield str(root)
        finally:
            run(pg_ctl, "-D", str(data), "-m", "immediate", "stop")
    finally:
        shutil.rmtree(root, ignore_errors=True)


@dataclass
class Queue:
    """The database, the way memory-mcp and the worker see it."""

    pool: asyncpg.Pool
    host: str
    tmp: Path
    workers: list[subprocess.Popen[bytes]]

    def start_worker(self) -> None:
        fake = self.tmp / "fake"
        fake.mkdir(exist_ok=True)
        (fake / "fastembed.py").write_text(FAKE_FASTEMBED, encoding="utf-8")
        with (self.tmp / f"worker-{len(self.workers)}.log").open("wb") as log:
            self.workers.append(subprocess.Popen(
                [sys.executable, "-c", START_WORKER],
                cwd=REPO_ROOT,
                env={
                    "PATH": os.environ["PATH"],
                    "PYTHONPATH": f"{fake}{os.pathsep}{REPO_ROOT}",
                    "PYTHONDONTWRITEBYTECODE": "1",
                    "PG_HOST": self.host,
                    "PG_DATABASE": "postgres",
                    "PG_USER": "gbrain",
                    "PG_PASSWORD": "",
                    "FAIL_WHILE": str(self.tmp / "fail"),
                    "SLOW_MARK": str(self.tmp / "slow"),
                },
                stdout=log, stderr=log,
            ))

    def logs(self) -> str:
        return "".join(p.read_text(errors="replace") for p in sorted(self.tmp.glob("*.log")))

    async def save(self, path: str, body: str) -> int:
        """Write a note the way ``update_document`` does."""
        doc_id, changed = await _upsert_document(
            self.pool, path, {}, body, body, "external", "admin"
        )
        if changed:
            await _queue_embedding(self.pool, doc_id)
        return doc_id

    async def indexed(self, doc_id: int) -> str:
        rows = await self.pool.fetch(
            "SELECT content FROM chunks WHERE doc_id = $1 ORDER BY position", doc_id
        )
        return " ".join(r["content"] for r in rows)

    async def statuses(self, doc_id: int) -> list[str]:
        rows = await self.pool.fetch(
            "SELECT status FROM embedding_jobs WHERE doc_id = $1 ORDER BY status", doc_id
        )
        return [r["status"] for r in rows]

    async def wait_indexed(self, doc_id: int, body: str) -> None:
        """Wait until the chunks hold ``body`` and no job of the note is left open."""
        deadline = time.monotonic() + 20
        while True:
            seen = await self.indexed(doc_id), await self.statuses(doc_id)
            if seen == (body, ["completed"]):
                return
            dead = [w.returncode for w in self.workers if w.poll() is not None]
            assert not dead, f"worker exited {dead}:\n{self.logs()[-3000:]}"
            assert time.monotonic() < deadline, f"stuck at {seen}:\n{self.logs()[-3000:]}"
            await asyncio.sleep(0.05)

    async def wait_status(self, doc_id: int, status: str) -> None:
        deadline = time.monotonic() + 20
        while status not in await self.statuses(doc_id):
            assert time.monotonic() < deadline, self.logs()[-3000:]
            await asyncio.sleep(0.05)


@pytest.fixture
async def queue(postgres: str, tmp_path: Path) -> AsyncIterator[Queue]:
    pool = await asyncpg.create_pool(host=postgres, database="postgres", user="gbrain")
    await pool.execute("TRUNCATE documents RESTART IDENTITY CASCADE")
    state = Queue(pool, postgres, tmp_path, [])
    try:
        yield state
    finally:
        for worker in state.workers:
            worker.kill()
            worker.wait(timeout=10)
        await pool.close()


async def test_every_edit_of_a_note_is_indexed(queue: Queue) -> None:
    queue.start_worker()
    for body in ("first text", "second text", "third text", "fourth text"):
        doc_id = await queue.save("50-external/a.md", body)
        await queue.wait_indexed(doc_id, body)

    other = await queue.save("50-external/b.md", "a new note")
    await queue.wait_indexed(other, "a new note")


async def test_edit_made_while_the_note_is_being_embedded_wins(queue: Queue) -> None:
    doc_id = await queue.save("50-external/a.md", "old text")
    queue.start_worker()
    await queue.wait_indexed(doc_id, "old text")

    await queue.save("50-external/a.md", "slow text")
    deadline = time.monotonic() + 20
    while not (queue.tmp / "slow").exists():
        assert time.monotonic() < deadline, queue.logs()[-3000:]
        await asyncio.sleep(0.02)
    await queue.save("50-external/a.md", "newest text")

    await queue.wait_indexed(doc_id, "newest text")


async def test_queue_left_behind_by_the_crash_loop_is_cleared(queue: Queue) -> None:
    """The state an affected server is in: completed, failed and pending at once."""
    doc_id = await queue.save("50-external/a.md", "newest text")
    await queue.pool.execute(
        "INSERT INTO embedding_jobs (doc_id, status) VALUES ($1, 'completed'), ($1, 'failed')",
        doc_id,
    )
    other = await queue.save("50-external/b.md", "waiting behind it")
    queue.start_worker()

    await queue.wait_indexed(doc_id, "newest text")
    await queue.wait_indexed(other, "waiting behind it")


async def test_note_that_was_marked_failed_is_indexed_without_a_new_edit(queue: Queue) -> None:
    """A model that could not load, or the old worker's silent failure."""
    (queue.tmp / "fail").touch()
    doc_id = await queue.save("50-external/a.md", "some text")
    queue.start_worker()
    await queue.wait_status(doc_id, "failed")

    (queue.tmp / "fail").unlink()

    await queue.wait_indexed(doc_id, "some text")


async def test_bad_note_does_not_stop_the_queue(queue: Queue) -> None:
    queue.start_worker()
    bad = await queue.save("50-external/bad.md", "poison one")
    await queue.wait_status(bad, "failed")
    for number, body in enumerate(("poison two", "poison three")):
        await queue.save("50-external/bad.md", body)
        good = await queue.save(f"50-external/good-{number}.md", f"good {number}")
        await queue.wait_indexed(good, f"good {number}")

    # And the note recovers as soon as its text can be embedded.
    await queue.save("50-external/bad.md", "repaired")
    await queue.wait_indexed(bad, "repaired")


async def test_two_workers_do_not_fight(queue: Queue) -> None:
    queue.start_worker()
    queue.start_worker()
    paths = [f"50-external/{n}.md" for n in range(12)]
    for round_number in range(6):
        for path in paths:
            await queue.save(path, f"{path} round {round_number}")
        await asyncio.sleep(0.05)

    for path in paths:
        doc_id = await queue.pool.fetchval("SELECT id FROM documents WHERE path = $1", path)
        await queue.wait_indexed(doc_id, f"{path} round 5")

    assert [w.poll() for w in queue.workers] == [None, None], queue.logs()[-3000:]
    assert "Traceback" not in queue.logs()


async def test_note_emptied_by_an_edit_leaves_the_index(queue: Queue) -> None:
    queue.start_worker()
    doc_id = await queue.save("50-external/a.md", "text to be removed")
    await queue.wait_indexed(doc_id, "text to be removed")

    await queue.save("50-external/a.md", "")

    await queue.wait_indexed(doc_id, "")


async def test_edit_does_not_wait_for_the_note_being_embedded(queue: Queue) -> None:
    """A writer holds the vault lock: waiting here would stall every other note."""
    doc_id = await queue.save("50-external/a.md", "old text")
    queue.start_worker()
    await queue.wait_indexed(doc_id, "old text")

    await queue.save("50-external/a.md", "slow text")
    deadline = time.monotonic() + 20
    while not (queue.tmp / "slow").exists():
        assert time.monotonic() < deadline, queue.logs()[-3000:]
        await asyncio.sleep(0.02)
    await queue.save("50-external/a.md", "newest text")

    # The embedding of "slow text" takes a second and is still running.
    assert await queue.indexed(doc_id) == "old text"
    await queue.wait_indexed(doc_id, "newest text")
