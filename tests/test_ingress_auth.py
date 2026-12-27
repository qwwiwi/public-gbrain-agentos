"""Nothing of an MCP server answers a request without valid credentials.

The real ASGI stack of each service as ``main()`` builds it; only Postgres and
the embedding model are replaced.
"""
from __future__ import annotations

import hashlib
import importlib
import json
import re
from collections.abc import Iterator
from typing import Any

import pytest

SERVICES = ("memory_mcp", "recall_mcp", "swarm_mcp", "task_mcp")
TOKEN = "good-token"
SECRET = "hermes-shared-secret"
ACCEPT = {"Accept": "application/json, text/event-stream"}


class FakePool:
    """``agent_tokens`` with one Bearer token and one HMAC agent."""

    down = False

    async def fetchrow(self, query: str, *args: Any) -> dict[str, Any] | None:
        if self.down:
            raise ConnectionRefusedError("database is down")
        if "agent_tokens" in query and args[0] == hashlib.sha256(TOKEN.encode()).hexdigest():
            return {"agent": "a", "can_write_scopes": ["*"], "can_read_scopes": ["*"]}
        return None

    async def fetch(self, query: str, *args: Any) -> list[dict[str, Any]]:
        if "hmac_secret_sha256" not in query:
            return []
        return [{
            "agent": "hermes", "can_write_scopes": [], "can_read_scopes": ["*"],
            "hmac_secret_sha256": hashlib.sha256(SECRET.encode()).hexdigest(),
        }]


@pytest.fixture(params=SERVICES)
def client(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    monkeypatch.setenv("PG_PASSWORD", "test")
    monkeypatch.setenv("MCP_PORT", "0")
    monkeypatch.setenv("GBRAIN_HMAC_SECRETS_JSON", json.dumps({"hermes": SECRET}))
    server = importlib.import_module(f"services.{request.param}.server")
    pool = FakePool()

    async def get_pool(*args: Any, **kwargs: Any) -> FakePool:
        return pool

    async def nothing(*args: Any, **kwargs: Any) -> int:
        return 0

    monkeypatch.setattr(server, "get_pool", get_pool)
    monkeypatch.setattr(server, "close_pool", nothing)
    if request.param == "swarm_mcp":
        monkeypatch.setattr(server.outbox, "bootstrap_recovery", nothing)
    if request.param == "recall_mcp":
        monkeypatch.setattr("fastembed.TextEmbedding", lambda *args, **kwargs: object())

    from starlette.testclient import TestClient

    app = server.AuthCaptureMiddleware(
        server.mcp.http_app(transport="streamable-http", stateless_http=True)
    )
    with TestClient(app) as test_client:
        test_client.pool = pool
        yield test_client


def _call(client: Any, method: str, headers: dict[str, str], params: Any = None) -> Any:
    body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}
    return client.post("/mcp", content=json.dumps(body), headers={**ACCEPT, **headers,
                       "Content-Type": "application/json"})


INITIALIZE = {
    "protocolVersion": "2025-03-26",
    "capabilities": {},
    "clientInfo": {"name": "probe", "version": "0"},
}


@pytest.mark.parametrize(
    "headers",
    [{}, {"Authorization": "Bearer wrong"}, {"Authorization": "Basic abc"},
     {"X-Hermes-Signature": "sha256=" + "0" * 64, "X-Hermes-Timestamp": "1"}],
    ids=["no-token", "unknown-token", "not-bearer", "bad-signature"],
)
@pytest.mark.parametrize("method", ["tools/list", "initialize"])
def test_discovery_is_refused(client: Any, method: str, headers: dict[str, str]) -> None:
    answer = _call(client, method, headers, INITIALIZE if method == "initialize" else None)

    assert answer.status_code == 401
    # No tool names, server name or version.
    assert set(answer.json()) == {"error"}
    assert not re.search(r"\d+\.\d+|mcp|tool", answer.text)


def test_other_addresses_tell_nothing_either(client: Any) -> None:
    assert client.get("/").status_code == 401


def test_token_opens_discovery(client: Any) -> None:
    answer = _call(client, "tools/list", {"Authorization": f"Bearer {TOKEN}"})

    assert answer.status_code == 200
    assert '"tools"' in answer.text


def test_signed_request_opens_discovery(client: Any) -> None:
    from services.shared.hmac_sign import sign_request

    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})
    answer = client.post("/mcp", content=body, headers={
        **ACCEPT, "Content-Type": "application/json",
        **sign_request(SECRET.encode(), body.encode()),
    })

    assert answer.status_code == 200
    assert '"tools"' in answer.text


def test_database_down_is_not_called_a_bad_token(client: Any) -> None:
    client.pool.down = True

    answer = _call(client, "tools/list", {"Authorization": f"Bearer {TOKEN}"})

    assert answer.status_code == 503
