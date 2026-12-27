"""No writer of memory-mcp may put a new note on top of another one.

Real tools and a real vault directory; Postgres is an in-memory table that
keeps ``documents.path`` unique and yields to the event loop on every query,
so parallel calls interleave as they do with a real pool.
"""
from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from services.memory_mcp import tools
from services.shared.auth import AgentContext
from tests.test_memory_mcp import ToolRecorder


class MemoryDb:
    """The part of asyncpg the note writers use, with a unique ``path``."""

    def __init__(self) -> None:
        self.documents: dict[str, dict[str, Any]] = {}
        self.jobs: list[int] = []
        self.fail_next_insert = False

    def _insert(self, path: str, frontmatter: str, body: str, sha256: str) -> int:
        if self.fail_next_insert:
            self.fail_next_insert = False
            raise RuntimeError("database is down")
        doc_id = len(self.documents) + 1
        self.documents[path] = {
            "id": doc_id, "path": path, "frontmatter": json.loads(frontmatter),
            "body": body, "sha256": sha256,
        }
        return doc_id

    async def fetchrow(self, query: str, *args: Any) -> dict[str, Any] | None:
        await asyncio.sleep(0)
        return self.documents.get(args[0]) if "FROM documents" in query else None

    async def fetch(self, query: str, *args: Any) -> list[dict[str, Any]]:
        await asyncio.sleep(0)
        if "SELECT path, frontmatter, body" not in query:
            return []
        return [
            row for path, row in self.documents.items()
            if path.startswith(args[0] + "/")
            and row["frontmatter"].get("is_latest") is not False
        ]

    async def fetchval(self, query: str, *args: Any) -> int | None:
        await asyncio.sleep(0)
        if "INSERT INTO documents" in query:
            if args[0] in self.documents:
                raise RuntimeError(f"duplicate key: {args[0]}")
            return self._insert(*args[:4])
        row = self.documents.get(args[0])
        return row["id"] if row else None

    async def execute(self, query: str, *args: Any) -> None:
        await asyncio.sleep(0)
        if "INSERT INTO documents" in query:
            if args[0] not in self.documents:
                self._insert(*args[:4])
        elif "UPDATE documents" in query and "jsonb_set" in query:
            self.documents[args[0]]["frontmatter"]["is_latest"] = False
        elif "UPDATE documents" in query:
            self.documents[args[6]].update(
                frontmatter=json.loads(args[0]), body=args[1], sha256=args[2]
            )
        elif "INSERT INTO embedding_jobs" in query:
            if args[0] not in self.jobs:
                self.jobs.append(args[0])

    def acquire(self) -> "MemoryDb":
        return self

    def transaction(self) -> "MemoryDb":
        return self

    async def __aenter__(self) -> "MemoryDb":
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None


Call = Callable[..., Awaitable[str]]


class Brain:
    """The registered tools over one vault and one database."""

    def __init__(self, vault: Path) -> None:
        self.vault = vault
        self.db = MemoryDb()
        recorder = ToolRecorder()

        async def get_pool() -> MemoryDb:
            return self.db

        tools.register_tools(recorder, str(vault), get_pool, tool_set="all")
        self.tools: dict[str, Call] = recorder.tools

    def files(self, folder: str) -> list[Path]:
        return sorted((self.vault / folder).rglob("*.md"))

    def texts(self, folder: str) -> str:
        return "\n".join(f.read_text(encoding="utf-8") for f in self.files(folder))


@pytest.fixture()
def brain(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Brain:
    seconds = iter(range(10_000))

    def ticking_clock() -> str:
        """Every call is later than the one before, as between real requests."""
        tick = next(seconds)
        return f"2026-05-05T10:{tick // 60 % 60:02d}:{tick % 60:02d}Z"

    monkeypatch.setattr(tools, "_now_iso", ticking_clock)
    monkeypatch.setattr(tools, "_today_iso", lambda: "2026-05-05")
    agent = AgentContext(agent="coder-agent", write_scopes=["*"], read_scopes=["*"])
    with patch.object(tools, "authenticate", new=AsyncMock(return_value=agent)):
        token = tools._REQUEST_AUTH.set("Bearer token")
        try:
            yield Brain(tmp_path)
        finally:
            tools._REQUEST_AUTH.reset(token)


OLD_DECISION = "30-decisions/2026-01-01-.md"


async def _decision(brain: Brain, title: str, body: str) -> str:
    return await brain.tools["create_decision_note"](title=title, body=body, tags=["t"])


async def _runbook(brain: Brain, title: str, body: str) -> str:
    return await brain.tools["create_runbook_note"](title=title, body=body, tags=["t"])


async def _error_pattern(brain: Brain, title: str, body: str) -> str:
    return await brain.tools["create_error_pattern_note"](
        title=title, category="ops", severity="low", trigger_condition="x",
        prevention_rule="y", body=body, tags=["t"],
    )


async def _external(brain: Brain, title: str, body: str) -> str:
    return await brain.tools["create_external_note"](
        source="web", url="", title=title, body=body, tags=["t"]
    )


async def _handoff(brain: Brain, title: str, body: str) -> str:
    return await brain.tools["create_handoff"](
        from_agent="coder-agent", to_agent="writer-agent", title=title, body=body
    )


async def _supersede(brain: Brain, title: str, body: str) -> str:
    old = brain.vault / OLD_DECISION
    if not old.exists():
        old.parent.mkdir(parents=True, exist_ok=True)
        old.write_text("---\ntype: decision\n---\n\n# Old\n\nold text\n", encoding="utf-8")
    return await brain.tools["supersede_decision"](
        old_path=OLD_DECISION, new_title=title, new_body=body, reason="r"
    )


WRITERS = {
    "decision": (_decision, "30-decisions"),
    "runbook": (_runbook, "70-runbooks"),
    "error-pattern": (_error_pattern, "80-error-patterns"),
    "external": (_external, "50-external"),
    "handoff": (_handoff, "90-inbox"),
    "supersede": (_supersede, "30-decisions"),
}

# Bodies share no words, so the decision auto-supersession stays out of the way.
FIRST = "кофе чай молоко сахар"
SECOND = "гора река поле лес"


def _new_files(brain: Brain, folder: str) -> list[Path]:
    return [f for f in brain.files(folder) if f.name != Path(OLD_DECISION).name]


@pytest.mark.parametrize("writer", WRITERS)
async def test_two_russian_titles_keep_both_notes(brain: Brain, writer: str) -> None:
    write, folder = WRITERS[writer]
    await write(brain, "Первая заметка", FIRST)
    await write(brain, "Совсем другая мысль", SECOND)

    assert len(_new_files(brain, folder)) == 2
    assert FIRST in brain.texts(folder) and SECOND in brain.texts(folder)


@pytest.mark.parametrize("writer", WRITERS)
async def test_same_title_with_other_text_gets_a_suffix(brain: Brain, writer: str) -> None:
    write, folder = WRITERS[writer]
    first = await write(brain, "Планы", FIRST)
    second = await write(brain, "Планы", SECOND)

    assert first.startswith("created: ") and second.startswith("created: ")
    assert first != second
    assert len(_new_files(brain, folder)) == 2
    assert FIRST in brain.texts(folder) and SECOND in brain.texts(folder)
    assert len(brain.db.documents) == 2


@pytest.mark.parametrize("writer", WRITERS)
async def test_repeated_call_changes_nothing(brain: Brain, writer: str) -> None:
    write, folder = WRITERS[writer]
    await write(brain, "Планы", FIRST)
    await write(brain, "Планы", SECOND)
    before = {f: f.read_text(encoding="utf-8") for f in brain.files(folder)}

    # The first of a name and the suffixed one behave alike.
    assert (await write(brain, "Планы", FIRST)).startswith("unchanged: ")
    assert (await write(brain, "Планы", SECOND)).startswith("unchanged: ")
    assert {f: f.read_text(encoding="utf-8") for f in brain.files(folder)} == before


@pytest.mark.parametrize("writer", WRITERS)
async def test_parallel_calls_with_one_title_keep_both(brain: Brain, writer: str) -> None:
    write, folder = WRITERS[writer]
    results = await asyncio.gather(
        write(brain, "Планы", FIRST), write(brain, "Планы", SECOND)
    )

    assert results[0] != results[1]
    assert len(_new_files(brain, folder)) == 2
    assert FIRST in brain.texts(folder) and SECOND in brain.texts(folder)


@pytest.mark.parametrize("writer", WRITERS)
async def test_parallel_identical_calls_make_one_note(brain: Brain, writer: str) -> None:
    write, folder = WRITERS[writer]
    results = await asyncio.gather(
        write(brain, "Планы", FIRST), write(brain, "Планы", FIRST)
    )

    assert sorted(r.split(":")[0] for r in results) == ["created", "unchanged"]
    assert len(_new_files(brain, folder)) == 1


async def test_russian_title_gives_a_readable_name(brain: Brain) -> None:
    result = await _external(brain, "Щётка для ёжика: объявление №5", FIRST)

    assert result == "created: 50-external/web/2026-05-05-shchyotka-dlya-yozhika-obyavlenie-5.md"


async def test_title_without_letters_gets_a_stable_name(brain: Brain) -> None:
    rocket = await _runbook(brain, "🚀🚀", FIRST)
    sparkles = await _runbook(brain, "✨", SECOND)

    assert not rocket.endswith("/.md") and rocket != sparkles
    assert (await _runbook(brain, "🚀🚀", FIRST)) == rocket.replace("created", "unchanged")


async def test_russian_source_gets_its_own_folder(brain: Brain) -> None:
    result = await brain.tools["create_external_note"](
        source="Телеграм", url="", title="t", body=FIRST, tags=[]
    )

    assert result == "created: 50-external/telegram/2026-05-05-t.md"


async def test_update_index_does_not_erase_a_runbook_titled_index(brain: Brain) -> None:
    await _runbook(brain, "Index", FIRST)
    await brain.tools["update_index"](folder="70-runbooks")

    assert FIRST in brain.texts("70-runbooks")


async def test_note_written_by_hand_is_not_overwritten(brain: Brain) -> None:
    mine = brain.vault / "70-runbooks" / "deploy.md"
    mine.parent.mkdir(parents=True)
    mine.write_text("my own words\n", encoding="utf-8")

    result = await _runbook(brain, "Deploy", FIRST)

    assert result == "created: 70-runbooks/deploy-2.md"
    assert mine.read_text(encoding="utf-8") == "my own words\n"


@pytest.mark.parametrize("writer", WRITERS)
async def test_failed_database_write_leaves_no_file(brain: Brain, writer: str) -> None:
    write, folder = WRITERS[writer]
    brain.db.fail_next_insert = True

    with pytest.raises(RuntimeError, match="database is down"):
        await write(brain, "Планы", FIRST)
    assert _new_files(brain, folder) == []

    retry = await write(brain, "Планы", FIRST)
    assert retry.startswith("created: ")
    assert "-2.md" not in retry


async def test_retry_repairs_a_file_that_never_reached_the_database(brain: Brain) -> None:
    """The process died between the file and the row."""
    first = await _runbook(brain, "Deploy", FIRST)
    brain.db.documents.clear()

    assert await _runbook(brain, "Deploy", FIRST) == first
    assert list(brain.db.documents) == ["70-runbooks/deploy.md"]


async def test_retry_queues_an_embedding_that_was_lost(brain: Brain) -> None:
    await _runbook(brain, "Deploy", FIRST)
    brain.db.jobs.clear()

    assert (await _runbook(brain, "Deploy", FIRST)).startswith("unchanged: ")
    assert brain.db.jobs == [1]


async def test_parallel_appends_to_a_new_daily_log(brain: Brain) -> None:
    append = brain.tools["append_daily_log"]

    results = await asyncio.gather(
        append(agent="coder-agent", body=FIRST), append(agent="coder-agent", body=SECOND)
    )

    assert all(r.startswith("appended: ") for r in results)
    assert FIRST in brain.texts("20-daily") and SECOND in brain.texts("20-daily")
    assert SECOND in brain.db.documents["20-daily/2026-05-05.md"]["body"]


@pytest.mark.parametrize("old_name", ["70-runbooks/.md", "70-runbooks/2026-01-01-.md"])
async def test_update_still_finds_a_note_with_an_old_name(brain: Brain, old_name: str) -> None:
    old = brain.vault / old_name
    old.parent.mkdir(parents=True)
    old.write_text("---\ntype: runbook\n---\n\nbefore\n", encoding="utf-8")

    assert await brain.tools["update_document"](path=old_name, body="after") == f"ok: {old_name}"
    assert "after" in old.read_text(encoding="utf-8")


async def test_repeat_with_windows_line_endings_changes_nothing(brain: Brain) -> None:
    await _runbook(brain, "Deploy", "раз\r\nдва")

    assert (await _runbook(brain, "Deploy", "раз\r\nдва")).startswith("unchanged: ")
    assert len(brain.files("70-runbooks")) == 1
