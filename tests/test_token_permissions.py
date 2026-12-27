"""A token issued for reading or recall changes and reads nothing beyond that.

The real tool handlers and the real authentication run; only the database and
the storage behind them are replaced.
"""
from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

import pytest

from services.swarm_mcp import server as swarm
from services.task_mcp import server as tasks

# (can_write_scopes, can_read_scopes), as scripts/issue-agent-token.py stores them.
Scopes = tuple[list[str], list[str]]

RECALL_ONLY: Scopes = ([], ["*"])

# Tokens the guides had people issue for working agents. None names 'swarm'.
WORKING_AGENTS: dict[str, Scopes] = {
    "admin": (["*"], ["*"]),
    "coordinator": (
        ["20-daily", "30-decisions", "50-external", "50-knowledge",
         "70-runbooks", "80-error-patterns", "90-inbox"],
    ) * 2,
    "inbox-agent": (["30-decisions", "50-external", "50-knowledge", "90-inbox"],) * 2,
    "reviewer": (["30-decisions", "80-error-patterns", "90-inbox"],) * 2,
    "writer-reading-all": (["90-inbox"], ["*"]),
    "task-board": (["10-tasks"],) * 2,
}

SWARM_CHANGES: dict[str, dict[str, Any]] = {
    "notify": {"to_agent": "bob", "payload": {"q": "?"}},
    "ack": {"task_id": "alice::bob::1"},
    "broadcast": {"agents": ["bob", "carol"], "payload": {"q": "?"}},
    "escalate": {"to_agent": "bob", "payload": {"q": "?"}, "reason": "late"},
}

TASK_READS: dict[str, dict[str, Any]] = {
    "task_get": {"task_id": 1},
    "task_list": {},
    "task_history": {"task_id": 1},
    "agent_status": {"agent_name": "bob"},
    "agent_list": {},
}


class _Tokens:
    """An ``agent_tokens`` table holding one token."""

    def __init__(self, scopes: Scopes) -> None:
        self.row = {"agent": "alice", "can_write_scopes": scopes[0], "can_read_scopes": scopes[1]}

    async def fetchrow(self, *_args: object) -> dict[str, object]:
        return self.row


class _Connection:
    async def __aenter__(self) -> "_Connection":
        return self

    async def __aexit__(self, *_exc: object) -> None:
        return None


class _Pool(_Tokens):
    def acquire(self) -> _Connection:
        return _Connection()


def _serve(
    monkeypatch: pytest.MonkeyPatch, server: Any, scopes: Scopes, storage: dict[Any, list[str]]
) -> list[str]:
    """Give ``server`` a caller with ``scopes``; return the storage calls made."""
    reached: list[str] = []
    pool = _Pool(scopes)

    async def get_pool() -> _Pool:
        return pool

    async def audit(*_args: object) -> None:
        return None

    def recorder(name: str) -> Callable[..., Awaitable[Any]]:
        async def record(*_args: object, **_kwargs: object) -> Any:
            reached.append(name)
            return None

        return record

    monkeypatch.setenv("PG_PASSWORD", "unused: the database is replaced")
    monkeypatch.setattr(server, "_get_pool", get_pool)
    monkeypatch.setattr(server, "log_audit", audit)
    for module, names in storage.items():
        for name in names:
            monkeypatch.setattr(module, name, recorder(name))
    return reached


async def _call(server: Any, tool: str, arguments: dict[str, Any]) -> Any:
    handler = getattr(server, tool)
    handler = getattr(handler, "fn", handler)  # registered tools are wrapped
    context = server._REQUEST_AUTH.set("Bearer some-token")
    try:
        return await handler(**arguments)
    finally:
        server._REQUEST_AUTH.reset(context)


def _swarm(monkeypatch: pytest.MonkeyPatch, scopes: Scopes) -> list[str]:
    return _serve(monkeypatch, swarm, scopes, {swarm.outbox: ["enqueue", "mark_acked"]})


def _tasks(monkeypatch: pytest.MonkeyPatch, scopes: Scopes) -> list[str]:
    return _serve(monkeypatch, tasks, scopes, {
        tasks.store: ["get_task", "list_tasks", "list_task_history"],
        tasks.agents_store: ["get_agent", "list_agents"],
    })


@pytest.mark.parametrize("tool", SWARM_CHANGES)
@pytest.mark.parametrize(
    "scopes",
    [
        RECALL_ONLY,
        ([], ["30-decisions"]),
        ([], ["*", "10-tasks"]),
        (["slots"], ["slots"]),
        (["read"], ["read"]),
    ],
    ids=["recall-only", "one-folder-reader", "task-reader", "slots-only", "made-up-scope"],
)
async def test_swarm_change_is_refused_without_permission(
    monkeypatch: pytest.MonkeyPatch, scopes: Scopes, tool: str
) -> None:
    reached = _swarm(monkeypatch, scopes)

    with pytest.raises(PermissionError, match="swarm"):
        await _call(swarm, tool, SWARM_CHANGES[tool])

    assert reached == []


@pytest.mark.parametrize("tool", SWARM_CHANGES)
@pytest.mark.parametrize(
    "scopes",
    [(["swarm"], ["*"]), *WORKING_AGENTS.values()],
    ids=["recall-with-swarm", *WORKING_AGENTS],
)
async def test_swarm_change_passes_with_permission(
    monkeypatch: pytest.MonkeyPatch, scopes: Scopes, tool: str
) -> None:
    reached = _swarm(monkeypatch, scopes)

    await _call(swarm, tool, SWARM_CHANGES[tool])

    assert reached


@pytest.mark.parametrize("tool", TASK_READS)
@pytest.mark.parametrize(
    "scopes",
    [RECALL_ONLY, ([], ["30-decisions"]), (["swarm"], ["*"]), (["slots"], ["slots"])],
    ids=["recall-only", "one-folder-reader", "swarm-only", "slots-only"],
)
async def test_task_read_is_refused_without_permission(
    monkeypatch: pytest.MonkeyPatch, scopes: Scopes, tool: str
) -> None:
    reached = _tasks(monkeypatch, scopes)

    with pytest.raises(PermissionError, match="10-tasks"):
        await _call(tasks, tool, TASK_READS[tool])

    assert reached == []


@pytest.mark.parametrize("tool", TASK_READS)
@pytest.mark.parametrize(
    "scopes",
    [([], ["*", "10-tasks"]), ([], ["10-tasks"]), *WORKING_AGENTS.values()],
    ids=["recall-with-tasks", "tasks-only-reader", *WORKING_AGENTS],
)
async def test_task_read_passes_with_permission(
    monkeypatch: pytest.MonkeyPatch, scopes: Scopes, tool: str
) -> None:
    reached = _tasks(monkeypatch, scopes)

    await _call(tasks, tool, TASK_READS[tool])

    assert reached
