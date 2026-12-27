"""Shared ASGI middleware that captures Bearer or Hermes HMAC auth.

This module provides :class:`HermesAwareAuthMiddleware` — a single
implementation of the auth-capture pattern used by all three MCP
services (memory, recall, swarm). Each service keeps a tiny local
``AuthCaptureMiddleware`` subclass so import sites and log lines stay
recognizable while the body-capture and replay logic lives here once.

Behavior:

* With ``verify`` set (every service sets it), a request without valid
  credentials is answered here with 401 and never reaches FastMCP, so tool
  discovery and server details need a token too. Tool handlers still check the
  caller and its scopes themselves.
* For non-HTTP scopes, pass through unchanged.
* If the request carries an ``Authorization`` header, capture the
  raw header string in the supplied :class:`~contextvars.ContextVar`
  and do **not** drain the body. Bearer always wins over HMAC when
  both headers are present.
* Otherwise, if the request carries both ``X-Hermes-Signature`` and
  ``X-Hermes-Timestamp``, read the full ASGI body, store an
  :class:`~services.shared.auth.HmacAuthValue` in the ContextVar,
  and replay the captured ASGI messages to the downstream app so
  FastMCP still sees the exact same body bytes.
* Otherwise, set the ContextVar to ``None`` and pass through.

Idempotency: if the middleware detects it has already wrapped the
same ContextVar (the ContextVar is currently set to a non-default
value mid-request), it passes through without re-reading the body so
double-wrapping does not corrupt downstream message ordering.
"""
from __future__ import annotations

import json
import logging
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from typing import Any

from services.shared.auth import AuthValue, HmacAuthValue, authenticate_captured
from services.shared.config import _env_bool, _env_int

logger = logging.getLogger(__name__)

Verifier = Callable[[AuthValue], Awaitable[None]]


def ingress_verifier(get_pool: Callable[[], Awaitable[Any]]) -> Verifier:
    """Build the credential check run before a request reaches FastMCP.

    Args:
        get_pool: The service's pool accessor.

    Returns:
        A coroutine that raises :class:`PermissionError` for missing or
        unknown credentials.
    """

    async def verify(auth_value: AuthValue) -> None:
        await authenticate_captured(
            auth_value,
            await get_pool(),
            _env_int("HMAC_TIMESTAMP_TOLERANCE_SECONDS", "300", 1, 86400),
            hmac_auth_enabled=_env_bool("GBRAIN_HMAC_AUTH_ENABLED", "1"),
        )

    return verify


def _header_lookup(headers: list[tuple[bytes, bytes]]) -> dict[bytes, bytes]:
    """Return a lowercased header lookup table from an ASGI header list."""
    out: dict[bytes, bytes] = {}
    for k, v in headers:
        out[k.lower()] = v
    return out


class HermesAwareAuthMiddleware:
    """ASGI middleware: capture Bearer string or HMAC headers + body.

    Use one instance per ContextVar. Service modules pass their own
    module-level ContextVar so different services do not bleed
    identity into each other.
    """

    def __init__(
        self,
        app: Any,
        request_auth_var: ContextVar[AuthValue],
        verify: Verifier | None = None,
    ) -> None:
        self.app = app
        self.request_auth_var = request_auth_var
        self.verify = verify

    async def _admit(self, auth_value: AuthValue, send: Any) -> bool:
        """Check the credentials; answer the request here when they fail."""
        if self.verify is None:
            return True
        try:
            await self.verify(auth_value)
        except PermissionError:
            await _refuse(send, 401, "unauthorized", [(b"www-authenticate", b"Bearer")])
            return False
        except Exception:  # the database, not the caller: say so
            logger.exception("could not check credentials")
            await _refuse(send, 503, "temporarily unavailable")
            return False
        return True

    async def __call__(
        self,
        scope: dict[str, Any],
        receive: Any,
        send: Any,
    ) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        # Idempotent double-wrap: if the ContextVar already holds a
        # non-default value, the outer wrapper has already captured
        # auth for this request. Pass through without re-reading.
        if self.request_auth_var.get() is not None:
            await self.app(scope, receive, send)
            return

        headers = _header_lookup(scope.get("headers", []) or [])

        bearer = headers.get(b"authorization")
        sig = headers.get(b"x-hermes-signature")
        ts = headers.get(b"x-hermes-timestamp")

        # Bearer wins over HMAC even when both header sets are present.
        if bearer is not None:
            header = bearer.decode("latin-1")
            if not await self._admit(header, send):
                return
            token_obj = self.request_auth_var.set(header)
            try:
                await self.app(scope, receive, send)
            finally:
                self.request_auth_var.reset(token_obj)
            return

        # HMAC path: only engaged when both Hermes headers are present.
        if sig is not None and ts is not None:
            body, messages = await _drain_body(receive)
            auth_value: AuthValue = HmacAuthValue(
                signature=sig.decode("latin-1"),
                timestamp=ts.decode("latin-1"),
                body=body,
            )
            if not await self._admit(auth_value, send):
                return
            token_obj = self.request_auth_var.set(auth_value)
            try:
                replayed_receive = _replay_receive(messages, receive)
                await self.app(scope, replayed_receive, send)
            finally:
                self.request_auth_var.reset(token_obj)
            return

        # No auth captured. Set explicit None so tool handlers can
        # distinguish "no header at all" from a malformed header.
        if not await self._admit(None, send):
            return
        token_obj = self.request_auth_var.set(None)
        try:
            await self.app(scope, receive, send)
        finally:
            self.request_auth_var.reset(token_obj)


async def _refuse(
    send: Any,
    status: int,
    reason: str,
    headers: list[tuple[bytes, bytes]] | None = None,
) -> None:
    """Send a short JSON error that says nothing about the server."""
    body = json.dumps({"error": reason}).encode("utf-8")
    await send({
        "type": "http.response.start",
        "status": status,
        "headers": [
            (b"content-type", b"application/json"),
            (b"content-length", str(len(body)).encode("ascii")),
            *(headers or []),
        ],
    })
    await send({"type": "http.response.body", "body": body})


async def _drain_body(receive: Any) -> tuple[bytes, list[dict[str, Any]]]:
    """Drain http.request messages, return (body, captured_messages).

    Stops at the first message where ``more_body`` is ``False``. The
    captured message list can be replayed verbatim to the downstream
    app so FastMCP sees the exact same ASGI sequence.
    """
    chunks: list[bytes] = []
    captured: list[dict[str, Any]] = []
    while True:
        message = await receive()
        captured.append(message)
        if message.get("type") == "http.request":
            chunks.append(message.get("body", b"") or b"")
            if not message.get("more_body"):
                break
        elif message.get("type") == "http.disconnect":
            break
    return b"".join(chunks), captured


def _replay_receive(messages: list[dict[str, Any]], receive: Any) -> Any:
    """Build an async receive callable that yields captured messages.

    After the last captured message it hands over to ``receive``. Reporting a
    disconnect there would make FastMCP drop the response of a client that is
    still waiting for it.
    """
    pending = list(messages)

    async def replay() -> dict[str, Any]:
        if pending:
            return pending.pop(0)
        return await receive()

    return replay
