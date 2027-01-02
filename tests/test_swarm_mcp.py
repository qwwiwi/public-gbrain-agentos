"""Smoke tests for swarm-mcp.

Unit smoke covers:
- AuthCaptureMiddleware ContextVar is exposed (server.py imports it)
- task_id generation is unique and well-formed
- backoff schedule is monotonic and capped
- virtual prompt formatter respects coordinator + smoke fast paths

Integration tests against a live Postgres are marked `@pytest.mark.integration`
and skipped unless GBRAIN_TEST_INTEGRATION=1.
"""
from __future__ import annotations

import asyncio
import datetime
import importlib
import json

import httpx
import pytest

from services.swarm_mcp.outbox import (
    BACKOFF_BASE_SEC,
    BACKOFF_CAP_SEC,
    compute_backoff_seconds,
    enqueue,
    make_task_id,
)
from services.swarm_mcp.server import _REQUEST_AUTH
from services.swarm_mcp.worker import (
    _PROMPT_MAX,
    _deliver_one,
    _format_virtual_prompt,
    _load_gateways,
    _render_payload_content,
)


def test_payload_content_rendered_inline():
    # The "(no title) + empty body" fix: content in non-title/body fields must
    # show inline, not be dropped.
    payload = {"type": "context_request", "question": "what breaks?",
               "deliverable": "a short answer", "_origin_task": "x::y"}
    prompt = _format_virtual_prompt("alice", "bob", "t::1", payload)
    assert "what breaks?" in prompt and "a short answer" in prompt
    # Internal keys stay hidden: assert on the VALUE (the key name also
    # appears in the ACTIONS template text).
    assert "x::y" not in prompt


def test_render_skips_title_body_and_empty():
    out = _render_payload_content({"title": "T", "body": "B", "q": "x", "e": ""})
    assert out == "q: x"


def test_long_prompt_clamped_with_hint():
    prompt = _format_virtual_prompt("a", "b", "t::big", {"big": "word " * 1500})
    assert len(prompt) <= 4096
    assert "truncated" in prompt


def test_truncation_keeps_actions_and_ack():
    # Oversized payload content must not eat the ACTIONS block (swarm.ack).
    for to_agent in ("bob", "coordinator-agent"):
        prompt = _format_virtual_prompt("a", to_agent, "t::big", {"big": "word " * 1500})
        assert len(prompt) <= _PROMPT_MAX
        assert "ACTIONS" in prompt
        assert 'swarm.ack(task_id="t::big")' in prompt
        assert prompt.startswith(f"[Inter-agent from a -> {to_agent}]")


def test_truncation_keeps_actions_with_huge_body():
    prompt = _format_virtual_prompt("a", "bob", "t::b", {"title": "T", "body": "x" * 9000})
    assert len(prompt) <= _PROMPT_MAX
    assert 'swarm.ack(task_id="t::b")' in prompt


def test_truncation_hint_names_no_disabled_tool():
    # get_delivery is `all`-mode only; the default `core` agent cannot call it.
    prompt = _format_virtual_prompt("a", "b", "t::big", {"big": "word " * 1500})
    assert "get_delivery" not in prompt
    assert "ask the sender" in prompt


def test_render_hides_nested_internal_keys():
    out = _render_payload_content(
        {"ctx": {"_internal": "NESTED", "ok": "KEEP"},
         "items": [{"_secret": "LISTED", "n": 1}, "plain"]}
    )
    assert "NESTED" not in out and "LISTED" not in out
    assert "KEEP" in out and "plain" in out


def test_render_tolerates_non_json_values_and_non_str_keys():
    out = _render_payload_content({1: "numeric key", "when": datetime.date(2026, 1, 2),
                                   "tags": {3, }})
    assert "1: numeric key" in out
    assert "2026-01-02" in out


@pytest.mark.parametrize(
    "key",
    ["token", "api_key", "X-Api-Key", "accessToken", "authorization", "password",
     "client_secret", "cookie", "private_key", "credentials", "auth", "tokens"],
)
def test_prompt_hides_values_that_look_like_credentials(key: str) -> None:
    # The prompt may be relayed to a chat, so a key sent by mistake stays out.
    for payload in (
        {key: "LEAKED"},
        {"context": [{"deep": {key: "LEAKED"}}]},
        {"body": {key: "LEAKED"}},
        {"title": {key: "LEAKED"}},
    ):
        prompt = _format_virtual_prompt("alice", "bob", "t::1", payload)
        assert "LEAKED" not in prompt, payload
        assert "looks like a credential" in prompt


def test_prompt_keeps_fields_that_only_resemble_credentials() -> None:
    prompt = _format_virtual_prompt("alice", "bob", "t::1", {
        "max_tokens": 4096, "tokens": 1500, "author": "carol", "tokenizer": "bpe",
    })
    for kept in ("max_tokens: 4096", "tokens: 1500", "author: carol", "tokenizer: bpe"):
        assert kept in prompt


def test_prompt_filters_structures_given_as_body_title_and_urgency() -> None:
    prompt = _format_virtual_prompt("alice", "bob", "t::1", {
        "body": {"_route": "HIDDEN", "ask": "KEEP-BODY"},
        "title": ["KEEP-TITLE", {"_route": "HIDDEN"}],
        "urgency": {"_route": "HIDDEN", "level": "KEEP-LEVEL"},
    })
    assert "HIDDEN" not in prompt
    for kept in ("KEEP-BODY", "KEEP-TITLE", "KEEP-LEVEL"):
        assert kept in prompt


def test_long_title_and_urgency_do_not_push_the_prompt_over_the_limit() -> None:
    title = "START " + "x" * 300 + " MIDDLE " + "x" * 9000
    prompt = _format_virtual_prompt(
        "alice", "bob", "t::1", {"title": title, "urgency": "u" * 9000}
    )
    assert len(prompt) <= _PROMPT_MAX
    assert "Task: START" in prompt
    # The rest of the title is not lost: it moves into the text below the header.
    assert "MIDDLE" in prompt
    assert 'swarm.ack(task_id="t::1")' in prompt


def _nested(levels: int) -> dict[str, object]:
    value: dict[str, object] = {"bottom": "x"}
    for _ in range(levels):
        value = {"n": value}
    return value


def test_deeply_nested_payload_is_rendered_up_to_a_depth() -> None:
    prompt = _format_virtual_prompt("alice", "bob", "t::1", {"q": "KEEP", "ctx": _nested(5000)})
    assert "KEEP" in prompt
    assert 'swarm.ack(task_id="t::1")' in prompt


def test_payload_that_cannot_be_rendered_fails_alone() -> None:
    # An exception here would leave the whole batch undelivered, every time.
    row = {
        "task_id": "t::1", "from_agent": "alice", "to_agent": "bob",
        "payload_json": '{"n":' * 100_000 + "1" + "}" * 100_000,
    }
    status, error = asyncio.run(
        _deliver_one(None, {"bob": "http://127.0.0.1:1/"}, row)  # type: ignore[arg-type]
    )
    assert status == "failed"
    assert "cannot be rendered" in error


PASTED = "Bearer abc123def456"  # made up


def test_prompt_hides_a_credential_pasted_into_the_text() -> None:
    for payload in (
        {"body": f"call it with Authorization: {PASTED} please"},
        {"title": f"{PASTED} does not work"},
        {"context": [{"log": f"> {PASTED}"}]},
        {"_escalation_reason": f"rejected: {PASTED}"},
        {"title": "x" * 190 + f" {PASTED}"},
    ):
        prompt = _format_virtual_prompt("alice", "bob", "t::1", payload)
        assert "abc123" not in prompt, payload
        assert "looks like a credential" in prompt


def _deliver_all(
    gateways: dict[str, str], answer: httpx.Response | Exception
) -> tuple[list[tuple[str, str]], list[str]]:
    """Deliver one row to each gateway with the real HTTP client, no network."""
    asked: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        asked.append(str(request.url))
        if isinstance(answer, Exception):
            raise answer
        return answer

    async def deliver() -> list[tuple[str, str]]:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            return [
                await _deliver_one(client, gateways, {
                    "task_id": f"t::{agent}", "from_agent": "alice", "to_agent": agent,
                    "payload_json": json.dumps({"body": "hi"}),
                })
                for agent in gateways
            ]

    return asyncio.run(deliver()), asked


@pytest.mark.parametrize(
    "address", ["http://127.0.0.1:80x9/hook", "http://[::1/hook", "gateway.example", "ftp://x/"],
    ids=["port", "bracket", "no-scheme", "other-scheme"],
)
def test_wrong_gateway_address_does_not_stop_the_other_deliveries(address: str) -> None:
    # An exception here would roll the batch back: what was sent is sent again.
    gateways = {"first": "http://one.example/", "broken": address, "last": "http://two.example/"}

    results, asked = _deliver_all(gateways, httpx.Response(200))

    assert [status for status, _ in results] == ["acked", "retry", "acked"]
    assert asked == ["http://one.example/", "http://two.example/"]
    assert "broken" in results[1][1] and "AGENT_GATEWAYS" in results[1][1]


@pytest.mark.parametrize("code", [400, 401, 404, 500, 502])
def test_answer_of_the_gateway_does_not_reach_the_log(code: int) -> None:
    results, _ = _deliver_all(
        {"bob": "http://one.example/"}, httpx.Response(code, text=f"bad request: {PASTED} private")
    )

    assert results == [("failed" if code < 500 else "retry", f"http_{code}")]


def test_connection_error_is_explained_without_the_credential() -> None:
    results, _ = _deliver_all(
        {"bob": "http://one.example/"}, httpx.ConnectError(f"refused, sent {PASTED}")
    )

    assert results[0][0] == "retry"
    assert "ConnectError: refused, sent" in results[0][1] and "abc123" not in results[0][1]


def test_credential_that_cannot_be_a_header_is_not_logged(monkeypatch: pytest.MonkeyPatch) -> None:
    """A line break pasted into the settings: the HTTP library quotes the value."""
    from services.swarm_mcp import worker

    for token in ("plainwords\nsecondline", "ключ"):
        monkeypatch.setattr(worker, "GATEWAY_TOKEN", token)
        results, _ = _deliver_all(
            {"bob": "http://one.example/"},
            httpx.LocalProtocolError(f"Illegal header value {token.encode()!r}"),
        )
        assert results[0][0] == "retry"
        assert "plainwords" not in results[0][1] and "secondline" not in results[0][1]


def test_too_long_task_id_is_refused_before_it_is_stored() -> None:
    with pytest.raises(ValueError, match="128"):
        asyncio.run(enqueue(None, "alice", "bob", {"q": "?"}, task_id="t" * 129))  # type: ignore[arg-type]


# --- Tool-gating helpers -----------------------------------------------------

# Swarm tools that must be registered regardless of GBRAIN_TOOLS value.
_ALWAYS_ON_SWARM_TOOLS = {"notify", "ack"}

# Swarm tools that are only registered in `all` mode.
_ALL_ONLY_SWARM_TOOLS = {
    "broadcast",
    "escalate",
    "stats",
    "get_delivery",
    "list_recent_deliveries",
    "list_my_pending",
}

_ALL_SWARM_TOOLS = _ALWAYS_ON_SWARM_TOOLS | _ALL_ONLY_SWARM_TOOLS


def _registered_tool_names(mcp_instance) -> set[str]:
    """Return the set of FastMCP tool names registered on an mcp instance."""
    return set(asyncio.run(mcp_instance.get_tools()))


def _reload_swarm_server_with_tool_set(
    monkeypatch: pytest.MonkeyPatch, tool_set: str
):
    """Reload services.swarm_mcp.server with GBRAIN_TOOLS=<tool_set>.

    Returns the freshly reloaded module so callers can inspect its `mcp`.
    """
    monkeypatch.setenv("GBRAIN_TOOLS", tool_set)
    import services.swarm_mcp.server as server_mod

    return importlib.reload(server_mod)


def test_request_auth_context_var_exists() -> None:
    """_REQUEST_AUTH must be importable -- middleware in server.py depends on it."""
    assert _REQUEST_AUTH is not None
    assert _REQUEST_AUTH.get() is None


def test_request_auth_round_trip() -> None:
    """Setting and resetting the ContextVar mirrors what the ASGI middleware does."""
    token = _REQUEST_AUTH.set("Bearer abc")
    try:
        assert _REQUEST_AUTH.get() == "Bearer abc"
    finally:
        _REQUEST_AUTH.reset(token)
    assert _REQUEST_AUTH.get() is None


def test_make_task_id_format() -> None:
    """task_id has shape from::to::nonce."""
    tid = make_task_id("a", "b")
    parts = tid.split("::")
    assert len(parts) == 3
    assert parts[0] == "a"
    assert parts[1] == "b"
    assert len(parts[2]) == 16  # 8 hex bytes


def test_make_task_id_unique() -> None:
    """Repeated calls produce distinct task_ids."""
    seen = {make_task_id("a", "b") for _ in range(50)}
    assert len(seen) == 50


def test_compute_backoff_monotonic_until_cap() -> None:
    """Backoff is exponential up to the cap."""
    prev = 0
    for attempt in range(1, 10):
        delay = compute_backoff_seconds(attempt)
        assert delay >= prev or delay == BACKOFF_CAP_SEC
        assert delay <= BACKOFF_CAP_SEC
        prev = delay
    assert compute_backoff_seconds(1) == BACKOFF_BASE_SEC


def test_compute_backoff_zero_attempts() -> None:
    """Zero attempts must not delay."""
    assert compute_backoff_seconds(0) == 0


def test_format_virtual_prompt_coordinator_fast_path(monkeypatch: pytest.MonkeyPatch) -> None:
    """Notifying the coordinator yields the ack-only fast path."""
    monkeypatch.setenv("COORDINATOR_AGENT", "coordinator-agent")
    # Re-import to pick up env var change.
    import importlib

    import services.swarm_mcp.worker as worker_mod
    importlib.reload(worker_mod)

    prompt = worker_mod._format_virtual_prompt(
        from_agent="agent-1",
        to_agent="coordinator-agent",
        task_id="agent-1::coordinator-agent::deadbeef",
        payload={"title": "Report from agent-1: X", "body": "did X"},
    )
    assert "ack-only fast path" in prompt
    assert "swarm.ack" in prompt
    # Hard rule: coordinator-targeted prompts must not instruct a second notify.
    assert "ALSO SEND A SHORT SUMMARY" not in prompt


def test_format_virtual_prompt_regular_path() -> None:
    """Non-coordinator targets get the full dual-report instructions."""
    prompt = _format_virtual_prompt(
        from_agent="agent-1",
        to_agent="agent-2",
        task_id="agent-1::agent-2::cafef00d",
        payload={"title": "Do thing", "body": "details"},
    )
    assert "ACTIONS" in prompt
    assert "swarm.ack" in prompt


def test_format_virtual_prompt_smoke_short_circuits() -> None:
    """`_smoke=true` payloads bypass the heavy dual-report flow."""
    prompt = _format_virtual_prompt(
        from_agent="agent-1",
        to_agent="agent-2",
        task_id="agent-1::agent-2::1234",
        payload={"title": "ping", "_smoke": True},
    )
    assert "ack-only fast path" in prompt


def test_load_gateways_handles_bad_json(monkeypatch: pytest.MonkeyPatch) -> None:
    """Malformed AGENT_GATEWAYS env yields an empty dict, not a crash."""
    monkeypatch.setenv("AGENT_GATEWAYS", "{not json}")
    assert _load_gateways() == {}


def test_load_gateways_handles_non_object(monkeypatch: pytest.MonkeyPatch) -> None:
    """AGENT_GATEWAYS that is JSON but not an object yields {}."""
    monkeypatch.setenv("AGENT_GATEWAYS", "[\"a\", \"b\"]")
    assert _load_gateways() == {}


def test_load_gateways_happy_path(monkeypatch: pytest.MonkeyPatch) -> None:
    """Well-formed map round-trips."""
    monkeypatch.setenv(
        "AGENT_GATEWAYS",
        '{"agent-1": "http://localhost:8089/hooks/agent"}',
    )
    out = _load_gateways()
    assert out == {"agent-1": "http://localhost:8089/hooks/agent"}


@pytest.mark.integration
def test_swarm_mcp_lists_tools_with_valid_auth() -> None:
    """End-to-end: valid Bearer should yield a non-empty tool list."""
    pytest.skip("swarm-mcp integration smoke not yet implemented")


@pytest.mark.integration
def test_swarm_mcp_missing_auth_returns_401() -> None:
    """End-to-end: no Authorization header → middleware rejects."""
    pytest.skip("swarm-mcp integration smoke not yet implemented")


@pytest.mark.integration
def test_swarm_mcp_bad_auth_returns_401() -> None:
    """End-to-end: unknown Bearer token → server rejects."""
    pytest.skip("swarm-mcp integration smoke not yet implemented")


# --- Tool-gating tests -------------------------------------------------------


def test_swarm_register_decorators_skipped_in_core(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """In core mode, non-always-on swarm tools must NOT be registered."""
    server_mod = _reload_swarm_server_with_tool_set(monkeypatch, "core")
    names = _registered_tool_names(server_mod.mcp)

    # Always-on tools are present.
    assert _ALWAYS_ON_SWARM_TOOLS.issubset(names), (
        f"notify/ack must be in core mode, got {names}"
    )
    # All-only tools are absent.
    leaked = names & _ALL_ONLY_SWARM_TOOLS
    assert not leaked, f"core mode leaked all-only tools: {leaked}"


def test_swarm_register_decorators_present_in_all(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """In all mode, every swarm tool must be registered."""
    server_mod = _reload_swarm_server_with_tool_set(monkeypatch, "all")
    names = _registered_tool_names(server_mod.mcp)

    missing = _ALL_SWARM_TOOLS - names
    assert not missing, f"all mode missing swarm tools: {missing}"


def test_swarm_notify_ack_always_on_both_modes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """notify and ack are registered in both core and all modes."""
    for tool_set in ("core", "all"):
        server_mod = _reload_swarm_server_with_tool_set(monkeypatch, tool_set)
        names = _registered_tool_names(server_mod.mcp)
        assert "notify" in names, (
            f"notify missing in tool_set={tool_set}; registered={names}"
        )
        assert "ack" in names, (
            f"ack missing in tool_set={tool_set}; registered={names}"
        )


# ---------------------------------------------------------------------------
# Hermes HMAC: _REQUEST_AUTH now holds AuthValue (str|HmacAuthValue|None)
# ---------------------------------------------------------------------------
def test_request_auth_accepts_hmac_value() -> None:
    """The swarm ContextVar must round-trip HmacAuthValue without typing errors."""
    from services.shared.auth import HmacAuthValue

    av = HmacAuthValue(signature="sha256=00", timestamp="1700000000", body=b"x")
    token = _REQUEST_AUTH.set(av)
    try:
        assert _REQUEST_AUTH.get() is av
    finally:
        _REQUEST_AUTH.reset(token)


def test_auth_capture_middleware_uses_shared_helper() -> None:
    """swarm AuthCaptureMiddleware subclasses HermesAwareAuthMiddleware."""
    from services.shared.asgi_auth import HermesAwareAuthMiddleware
    from services.swarm_mcp.server import AuthCaptureMiddleware

    assert issubclass(AuthCaptureMiddleware, HermesAwareAuthMiddleware)
