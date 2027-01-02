"""The message queue against a real Postgres: reused ids and who reads what.

The tool handlers, the authentication and the SQL are the real ones.
"""
from __future__ import annotations

import hashlib
import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import asyncpg
import pytest
import pytest_asyncio

from services.swarm_mcp import outbox
from services.swarm_mcp import server as swarm

MIGRATIONS = Path(__file__).resolve().parent.parent / "migrations"
MIGRATION = MIGRATIONS / "001_initial_schema.sql"


def _table(name: str) -> str:
    """One CREATE TABLE of the migration; the rest of it needs pgvector."""
    sql = MIGRATION.read_text(encoding="utf-8")
    start = sql.index(f"CREATE TABLE IF NOT EXISTS {name} (")
    return sql[start : sql.index(");", start) + 2]


@pytest_asyncio.fixture
async def pool(postgres: dict[str, str]) -> AsyncIterator[asyncpg.Pool]:
    """An empty queue and its agents; the token of each is its name."""
    async with asyncpg.create_pool(
        host=postgres["PGHOST"], user=postgres["PGUSER"], database=postgres["PGDATABASE"],
        min_size=1, max_size=4,
    ) as pool:
        for table in ("delivery_outbox", "agent_tokens"):
            await pool.execute(f"DROP TABLE IF EXISTS {table}; {_table(table)}")
        for agent, write, read in (
            ("alice", ["30-decisions"], ["30-decisions"]),
            ("bob", ["swarm"], ["*"]),
            ("reader", [], ["*"]),
            ("dashboard", [], ["*", "swarm-all"]),
            ("admin", ["*"], ["*", "swarm-all"]),
            ("full-writer", ["*"], ["*"]),
        ):
            await pool.execute(
                "INSERT INTO agent_tokens (agent, token_sha256, can_write_scopes, can_read_scopes)"
                " VALUES ($1, $2, $3, $4)",
                agent, hashlib.sha256(agent.encode()).hexdigest(), write, read,
            )
        yield pool


@pytest.fixture
def as_agent(pool: asyncpg.Pool, monkeypatch: pytest.MonkeyPatch) -> Any:
    """Call a swarm tool with the token of an agent."""
    async def get_pool() -> asyncpg.Pool:
        return pool

    async def audit(*_args: object) -> None:
        return None

    monkeypatch.setenv("PG_PASSWORD", "unused")
    monkeypatch.setattr(swarm, "_get_pool", get_pool)
    monkeypatch.setattr(swarm, "log_audit", audit)

    async def call(agent: str, tool: str, **arguments: object) -> Any:
        handler = getattr(swarm, tool)
        context = swarm._REQUEST_AUTH.set(f"Bearer {agent}")
        try:
            return await getattr(handler, "fn", handler)(**arguments)
        finally:
            swarm._REQUEST_AUTH.reset(context)

    return call


async def test_same_message_sent_again_is_stored_once(as_agent: Any, pool: asyncpg.Pool) -> None:
    for payload in ({"q": "?", "n": [1, {"a": None}]}, {"n": [1, {"a": None}], "q": "?"}):
        answer = await as_agent("alice", "notify", to_agent="bob", payload=payload, task_id="job-1")
        assert answer["task_id"] == "job-1"

    assert await pool.fetchval("SELECT count(*) FROM delivery_outbox") == 1


@pytest.mark.parametrize(
    ("sender", "recipient", "payload"),
    [("bob", "carol", {"q": "first"}), ("alice", "dave", {"q": "first"}),
     ("alice", "carol", {"q": "second"})],
    ids=["sender", "recipient", "payload"],
)
async def test_id_of_another_message_is_refused(
    as_agent: Any, pool: asyncpg.Pool, sender: str, recipient: str, payload: dict[str, str]
) -> None:
    await as_agent("alice", "notify", to_agent="carol", payload={"q": "first"}, task_id="job-1")
    before = await pool.fetchrow("SELECT * FROM delivery_outbox")

    with pytest.raises(ValueError, match="job-1.*already used.*not sent") as refusal:
        await as_agent(sender, "notify", to_agent=recipient, payload=payload, task_id="job-1")

    assert "first" not in str(refusal.value)
    assert await pool.fetch("SELECT * FROM delivery_outbox") == [before]


@pytest.mark.parametrize("agent", ["reader", "alice", "full-writer"])
async def test_agent_sees_only_its_own_messages_in_the_queue(
    as_agent: Any, pool: asyncpg.Pool, agent: str
) -> None:
    await outbox.enqueue(pool, "bob", "carol", {"text": "PRIVATE"}, "foreign")
    await outbox.enqueue(pool, agent, "bob", {"text": "sent"}, "sent")
    await outbox.enqueue(pool, "bob", agent, {"text": "received"}, "received")

    recent = await as_agent(agent, "list_recent_deliveries")
    pending = await as_agent(agent, "list_recent_deliveries", status_filter="pending")

    assert {row["task_id"] for row in recent} == {"sent", "received"}
    assert "PRIVATE" not in json.dumps([recent, pending])
    assert await as_agent(agent, "get_delivery", task_id="foreign") is None
    assert (await as_agent(agent, "get_delivery", task_id="sent"))["payload"] == {"text": "sent"}
    assert (await as_agent(agent, "get_delivery", task_id="received"))["from_agent"] == "bob"
    assert await as_agent(agent, "stats") == {"pending": 2}


@pytest.mark.parametrize("agent", ["dashboard", "admin"])
async def test_operator_sees_the_whole_queue(
    as_agent: Any, pool: asyncpg.Pool, agent: str
) -> None:
    await outbox.enqueue(pool, "bob", "carol", {"text": "hi"}, "foreign")

    assert [row["task_id"] for row in await as_agent(agent, "list_recent_deliveries")] == ["foreign"]
    assert (await as_agent(agent, "get_delivery", task_id="foreign"))["payload"] == {"text": "hi"}
    assert await as_agent(agent, "stats") == {"pending": 1}


async def test_upgrade_gives_the_installers_admin_the_whole_queue_by_name(
    as_agent: Any, pool: asyncpg.Pool
) -> None:
    """Before 0.2.0 the installer issued the admin token without 'swarm-all'."""
    await pool.execute("UPDATE agent_tokens SET can_read_scopes = '{*}' WHERE agent = 'admin'")
    await outbox.enqueue(pool, "bob", "carol", {"text": "hi"}, "foreign")
    assert await as_agent("admin", "list_recent_deliveries") == []

    for _ in range(2):
        for path in sorted(MIGRATIONS.glob("*admin*.sql")):
            await pool.execute(path.read_text(encoding="utf-8"))

    assert [row["task_id"] for row in await as_agent("admin", "list_recent_deliveries")] == ["foreign"]
    rights = dict(await pool.fetch("SELECT agent, can_read_scopes FROM agent_tokens"))
    assert rights == {
        "alice": ["30-decisions"], "bob": ["*"], "reader": ["*"],
        "dashboard": ["*", "swarm-all"], "admin": ["*", "swarm-all"], "full-writer": ["*"],
    }


async def test_upgrade_leaves_an_admin_without_full_rights_alone(pool: asyncpg.Pool) -> None:
    await pool.execute(
        "UPDATE agent_tokens SET can_write_scopes = '{90-inbox}', can_read_scopes = '{90-inbox}'"
        " WHERE agent = 'admin'"
    )

    (migration,) = MIGRATIONS.glob("*admin*.sql")
    await pool.execute(migration.read_text(encoding="utf-8"))

    read = await pool.fetchval("SELECT can_read_scopes FROM agent_tokens WHERE agent = 'admin'")
    assert read == ["90-inbox"]
