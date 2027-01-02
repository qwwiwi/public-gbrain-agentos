#!/usr/bin/env python3
"""issue-agent-token.py — generate a Bearer token and register it in `agent_tokens`.

Usage:
    issue-agent-token.py --agent <name> --scopes '30-decisions,80-error-patterns'
    issue-agent-token.py --agent <name> --scopes '' --read-scopes '*'   # recall only
    issue-agent-token.py --agent admin --scopes '*' --read-scopes '*,swarm-all'
    issue-agent-token.py --agent <name> --revoke
    issue-agent-token.py --agent <name> --revoke-id <token_sha256_prefix>

Scopes are vault folder names (see services/memory_mcp/path_guard.py), plus
'10-tasks' (task board), 'swarm' (send and acknowledge messages between
agents), 'swarm-all' (read scope: see the messages of all agents), 'slots'
(slot tools) and '*' (everything except 'swarm-all', which is always given by
name). Any other name grants nothing and is refused. An agent that writes a folder, '10-tasks' or '*' may also send
messages and read tasks; a recall-only one needs the right by name
(docs/security.md).

Behaviour:
    1. Generate a 256-bit random token (base64url, ~43 chars).
    2. Compute sha256(token).
    3. INSERT into `agent_tokens (agent, token_sha256, can_write_scopes, can_read_scopes)`.
    4. Print the raw token ONCE to stdout. It cannot be recovered later.

Database credentials are read from environment (preferred) or `.env` in the repo root:
    PG_DATABASE, PG_USER, PG_HOST (default /var/run/postgresql), PG_PORT (default 5432),
    PG_PASSWORD (optional — required for TCP host auth, ignored on peer auth via socket).
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import os
import secrets
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from services.memory_mcp.path_guard import ALLOWED_SCOPES  # noqa: E402

# Vault folders, plus the scopes that are not folders and the wildcard.
KNOWN_SCOPES = ALLOWED_SCOPES | {"10-tasks", "swarm", "swarm-all", "slots", "*"}


def load_dotenv(path: Path) -> None:
    """Tiny .env loader. Skips comments and blank lines."""
    if not path.is_file():
        return
    for raw in path.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, _, v = line.partition("=")
        k = k.strip()
        v = v.strip().strip("'").strip('"')
        os.environ.setdefault(k, v)


def parse_scopes(s: str) -> list[str]:
    """Parse a comma-separated scope list. '*' means wildcard (single-element list)."""
    if s.strip() == "*":
        return ["*"]
    return [item.strip() for item in s.split(",") if item.strip()]


def scope_error(write_scopes: list[str], read_scopes: list[str]) -> str | None:
    """Explain why these scopes would not work, or return None if they will."""
    unknown = sorted(set(write_scopes + read_scopes) - KNOWN_SCOPES)
    if unknown:
        problem = f"unknown scope(s): {', '.join(unknown)} (they grant nothing)"
    elif not write_scopes and not read_scopes:
        problem = "these scopes grant nothing"
    else:
        return None
    return (
        f"{problem}. Valid scopes: {', '.join(sorted(KNOWN_SCOPES))}. "
        "For a recall-only token use: --scopes '' --read-scopes '*'"
    )


def _resolve_db_kwargs() -> dict[str, str | int]:
    """Build asyncpg connect kwargs from env. Mirrors services/shared/config.py logic."""
    db_name = os.environ.get("PG_DATABASE", "gbrain")
    db_user = os.environ.get("PG_USER", "gbrain")
    db_host = os.environ.get("PG_HOST", "/var/run/postgresql")
    db_port = int(os.environ.get("PG_PORT") or "5432")
    db_password = os.environ.get("PG_PASSWORD", "")

    kwargs: dict[str, str | int] = {
        "database": db_name,
        "user": db_user,
        "host": db_host,
        "port": db_port,
    }
    # asyncpg silently ignores password on peer-auth unix sockets, so passing
    # it unconditionally when set is safe.
    if db_password:
        kwargs["password"] = db_password
    return kwargs


async def _issue(agent: str, write_scopes: list[str], read_scopes: list[str]) -> str:
    import asyncpg  # imported lazily so --help works without the venv

    token = secrets.token_urlsafe(32)  # 256-bit
    token_sha256 = hashlib.sha256(token.encode("ascii")).hexdigest()

    conn = await asyncpg.connect(**_resolve_db_kwargs())
    try:
        await conn.execute(
            """
            INSERT INTO agent_tokens (agent, token_sha256, can_write_scopes, can_read_scopes)
            VALUES ($1, $2, $3, $4)
            ON CONFLICT (agent) DO UPDATE
              SET token_sha256 = EXCLUDED.token_sha256,
                  can_write_scopes = EXCLUDED.can_write_scopes,
                  can_read_scopes = EXCLUDED.can_read_scopes,
                  last_rotated = now(),
                  revoked_at = NULL
            """,
            agent, token_sha256, write_scopes, read_scopes,
        )
    finally:
        await conn.close()

    print(
        f"# agent={agent} sha256={token_sha256[:12]}... "
        f"write_scopes={write_scopes} read_scopes={read_scopes}",
        file=sys.stderr,
    )
    return token


async def _revoke(agent: str, revoke_id: str | None) -> int:
    """Revoke tokens for an agent. Returns count of rows affected."""
    import asyncpg

    conn = await asyncpg.connect(**_resolve_db_kwargs())
    try:
        if revoke_id:
            # Match by sha256 prefix (first N chars). User passes the short id
            # shown on issue (e.g. first 12 chars). Match `token_sha256 LIKE 'prefix%'`.
            result = await conn.execute(
                """
                UPDATE agent_tokens
                SET revoked_at = now()
                WHERE agent = $1 AND token_sha256 LIKE $2 AND revoked_at IS NULL
                """,
                agent, f"{revoke_id}%",
            )
        else:
            result = await conn.execute(
                """
                UPDATE agent_tokens
                SET revoked_at = now()
                WHERE agent = $1 AND revoked_at IS NULL
                """,
                agent,
            )
        # asyncpg returns 'UPDATE N' where N is row count.
        try:
            count = int(result.split()[-1])
        except (ValueError, IndexError):
            count = 0
        return count
    finally:
        await conn.close()


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--agent", required=True, help="agent name (unique identifier)")
    parser.add_argument(
        "--scopes",
        default=None,
        help="comma-separated folders (e.g. '30-decisions,90-inbox') or '*' for admin",
    )
    parser.add_argument(
        "--read-scopes",
        default=None,
        help="read scopes; omitted: same as --scopes; '': no read access",
    )
    parser.add_argument(
        "--revoke",
        action="store_true",
        help="revoke all active tokens for the agent (sets revoked_at = now())",
    )
    parser.add_argument(
        "--revoke-id",
        default=None,
        help="revoke a specific token by sha256 prefix (e.g. first 12 chars)",
    )
    args = parser.parse_args(argv)

    load_dotenv(REPO_ROOT / ".env")

    try:
        import asyncpg  # noqa: F401 - presence check
    except ImportError:
        print(
            "ERROR: asyncpg not installed. Activate the venv first: "
            "source ${INSTALL_DIR}/.venv/bin/activate",
            file=sys.stderr,
        )
        return 2

    if args.revoke or args.revoke_id:
        n = asyncio.run(_revoke(args.agent, args.revoke_id))
        print(f"# revoked {n} token(s) for agent={args.agent}", file=sys.stderr)
        return 0 if n > 0 else 1

    if args.scopes is None:
        parser.error("either --scopes or --revoke/--revoke-id is required")

    write_scopes = parse_scopes(args.scopes)
    read_scopes = (
        write_scopes if args.read_scopes is None else parse_scopes(args.read_scopes)
    )

    error = scope_error(write_scopes, read_scopes)
    if error:
        parser.error(error)

    token = asyncio.run(_issue(args.agent, write_scopes, read_scopes))

    # Print the raw token ONCE. Caller is responsible for capturing it.
    print(token)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
