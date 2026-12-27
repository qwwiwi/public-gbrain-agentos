"""A saved note stays saved: across processes, index rebuilds and failures."""
from __future__ import annotations

import asyncio
import copy
import os
import resource
import signal
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from services.memory_mcp import tools
from services.shared.auth import AgentContext
from tests.test_note_filenames import Brain, MemoryDb, brain  # noqa: F401  (fixture)

REPO_ROOT = Path(__file__).resolve().parent.parent

NOTE = {"source": "web", "url": "", "title": "Заметка", "body": "Купить корм", "tags": []}


class TransactionalDb(MemoryDb):
    """``MemoryDb`` whose failed transaction leaves nothing behind."""

    fail_next_job = False

    def transaction(self) -> "_Rollback":  # type: ignore[override]
        return _Rollback(self)

    async def execute(self, query: str, *args: Any) -> None:
        if "INSERT INTO embedding_jobs" in query and self.fail_next_job:
            self.fail_next_job = False
            raise RuntimeError("the queue is not available")
        await super().execute(query, *args)


class _Rollback:
    def __init__(self, db: MemoryDb) -> None:
        self.db = db

    async def __aenter__(self) -> None:
        self.before = copy.deepcopy((self.db.documents, self.db.jobs))

    async def __aexit__(self, kind: object, *exc: object) -> None:
        if kind is not None:
            self.db.documents, self.db.jobs = self.before


def _transactional(brain: Brain) -> TransactionalDb:  # noqa: F811
    brain.db.__class__ = TransactionalDb
    return brain.db  # type: ignore[return-value]


@pytest.mark.parametrize("tool", ["create_external_note", "create_runbook_note"])
async def test_note_and_its_indexing_job_are_saved_together(brain: Brain, tool: str) -> None:  # noqa: F811
    """The bot says "not saved" on an error, so nothing may be half saved."""
    db = _transactional(brain)
    args = NOTE if tool == "create_external_note" else {
        "title": "Заметка", "body": "Купить корм", "tags": []
    }

    db.fail_next_job = True
    with pytest.raises(RuntimeError, match="queue"):
        await brain.tools[tool](**args)

    assert db.documents == {} and db.jobs == []
    assert list(brain.vault.rglob("*.md")) == []

    assert (await brain.tools[tool](**args)).startswith("created: ")
    assert len(db.documents) == 1 and db.jobs == [1]


async def test_failed_queue_does_not_hide_an_edit_from_the_retry(brain: Brain) -> None:  # noqa: F811
    db = _transactional(brain)
    path = (await brain.tools["create_external_note"](**NOTE)).split(": ", 1)[1]
    db.jobs.clear()  # the first job has been processed

    db.fail_next_job = True
    with pytest.raises(RuntimeError, match="queue"):
        await brain.tools["update_document"](path=path, body="Новый текст")

    assert (await brain.tools["update_document"](path=path, body="Новый текст")).startswith("ok: ")
    assert db.jobs == [1], "the edit never reaches search"


async def test_saved_note_is_reported_saved_when_the_queue_is_down(brain: Brain) -> None:  # noqa: F811
    db = _transactional(brain)
    await brain.tools["create_external_note"](**NOTE)
    db.jobs.clear()

    db.fail_next_job = True
    again = await brain.tools["create_external_note"](**NOTE)

    assert again.startswith("unchanged: ")


class _GatedDb(MemoryDb):
    """Its first insert waits for the test, then fails."""

    def __init__(self) -> None:
        super().__init__()
        self.waiting = asyncio.Event()
        self.go = asyncio.Event()

    async def fetchval(self, query: str, *args: Any) -> int | None:
        if "INSERT INTO documents" in query:
            self.waiting.set()
            await self.go.wait()
            raise RuntimeError("database is down")
        return await super().fetchval(query, *args)


async def test_failed_writer_does_not_remove_another_process_note(brain: Brain) -> None:  # noqa: F811
    """Two memory services over one vault: each has its own in-process state."""
    other = Brain(brain.vault)
    failing = _GatedDb()
    healthy = other.db
    brain.db = failing

    first = asyncio.create_task(brain.tools["create_external_note"](**NOTE))
    await failing.waiting.wait()
    second = asyncio.create_task(other.tools["create_external_note"](**NOTE))
    done, _ = await asyncio.wait({second}, timeout=0.3)
    failing.go.set()
    with pytest.raises(RuntimeError, match="database is down"):
        await first
    result = await second

    assert result.startswith("created: ")
    path = result.split(": ", 1)[1]
    assert path in healthy.documents
    assert (brain.vault / path).exists(), "the acknowledged note was deleted"


APPEND = """
import asyncio, pathlib, sys, time
from unittest.mock import AsyncMock
from services.memory_mcp import tools
from services.shared.auth import AgentContext
from tests.test_note_filenames import Brain

read = pathlib.Path.read_text
def slow_read(path, *args, **kwargs):
    text = read(path, *args, **kwargs)
    time.sleep(1)
    return text

tools._today_iso = lambda: "2026-05-05"
tools.authenticate = AsyncMock(return_value=AgentContext("a", ["*"], ["*"]))

async def main():
    brain = Brain(pathlib.Path(sys.argv[1]))
    tools._REQUEST_AUTH.set("Bearer t")
    pathlib.Path.read_text = slow_read
    await brain.tools["append_daily_log"](agent="a", body=sys.argv[2])

asyncio.run(main())
"""


def test_two_processes_do_not_lose_a_daily_log_entry(tmp_path: Path) -> None:
    log = tmp_path / "20-daily" / "2026-05-05.md"
    log.parent.mkdir()
    log.write_text("# 2026-05-05\n", encoding="utf-8")
    env = {**os.environ, "PYTHONPATH": str(REPO_ROOT), "PYTHONDONTWRITEBYTECODE": "1"}

    writers = [
        subprocess.Popen(
            [sys.executable, "-c", APPEND, str(tmp_path), entry],
            cwd=REPO_ROOT, env=env, stderr=subprocess.PIPE, text=True,
        )
        for entry in ("первая запись", "вторая запись")
    ]
    errors = [writer.communicate(timeout=90)[1] for writer in writers]

    assert [writer.returncode for writer in writers] == [0, 0], errors
    text = log.read_text(encoding="utf-8")
    assert "первая запись" in text and "вторая запись" in text


def _runbook(vault: Path, name: str, title: str) -> Path:
    note = vault / "70-runbooks" / name
    note.parent.mkdir(parents=True, exist_ok=True)
    note.write_text(f"---\ntype: runbook\n---\n\n# {title}\n\nСекретный шаг\n", encoding="utf-8")
    return note


async def test_index_rebuild_keeps_a_runbook_saved_as_index_md(brain: Brain) -> None:  # noqa: F811
    """An install from before the upgrade may hold a note there."""
    old = _runbook(brain.vault, "index.md", "Index")
    before = old.read_text(encoding="utf-8")

    result = await brain.tools["update_index"](folder="70-runbooks")

    assert old.read_text(encoding="utf-8") == before
    assert "70-runbooks/_index.md" in result
    index = (brain.vault / "70-runbooks" / "_index.md").read_text(encoding="utf-8")
    assert "(70-runbooks/index.md)" in index


async def test_index_rebuild_is_repeatable_and_skips_generated_files(brain: Brain) -> None:  # noqa: F811
    _runbook(brain.vault, "one.md", "One")
    stale = brain.vault / "70-runbooks" / "index.md"
    stale.write_text("# Index: 70-runbooks\n\n- [Gone](70-runbooks/gone.md)\n", encoding="utf-8")

    await brain.tools["update_index"](folder="70-runbooks")
    result = await brain.tools["update_index"](folder="70-runbooks")

    assert "(1 entries)" in result
    index = (brain.vault / "70-runbooks" / "_index.md").read_text(encoding="utf-8")
    assert "one.md" in index and "index.md)" not in index


async def test_index_rebuild_refuses_to_overwrite_a_note(brain: Brain) -> None:  # noqa: F811
    note = _runbook(brain.vault, "_index.md", "Mine")
    before = note.read_text(encoding="utf-8")

    with pytest.raises(ValueError, match="_index.md"):
        await brain.tools["update_index"](folder="70-runbooks")

    assert note.read_text(encoding="utf-8") == before


@contextmanager
def _disk_full() -> Iterator[None]:
    """No file can grow past a few bytes, as on a full disk."""
    before = resource.getrlimit(resource.RLIMIT_FSIZE)
    handler = signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
    resource.setrlimit(resource.RLIMIT_FSIZE, (8, before[1]))
    try:
        yield
    finally:
        resource.setrlimit(resource.RLIMIT_FSIZE, before)
        signal.signal(signal.SIGXFSZ, handler)


@pytest.mark.parametrize("tool", ["update_document", "append_daily_log"])
async def test_full_disk_does_not_empty_an_existing_note(brain: Brain, tool: str) -> None:  # noqa: F811
    if tool == "update_document":
        path = (await brain.tools["create_external_note"](**NOTE)).split(": ", 1)[1]
        args = {"path": path, "body": "Новый длинный текст заметки"}
    else:
        await brain.tools["append_daily_log"](agent="a", body="Первая запись дня")
        path = str(next(brain.vault.rglob("20-daily/*.md")).relative_to(brain.vault))
        args = {"agent": "a", "body": "Вторая запись дня"}
    note = brain.vault / path
    before, mode = note.read_bytes(), note.stat().st_mode

    with _disk_full(), pytest.raises(OSError):
        await brain.tools[tool](**args)

    assert note.read_bytes() == before
    assert sorted(p.name for p in note.parent.iterdir()) == [note.name]

    await brain.tools[tool](**args)
    assert note.read_bytes() != before
    assert note.stat().st_mode == mode
