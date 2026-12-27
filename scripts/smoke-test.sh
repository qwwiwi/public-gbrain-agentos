#!/usr/bin/env bash
# smoke-test.sh — verify the three MCP services answer `tools/list` over HTTP.
#
# Usage:
#   bash scripts/smoke-test.sh                    # uses localhost ports
#   MCP_BASE=https://mcp.example.com bash ...     # uses domain (Caddy path routing)
#
# Reads admin token from $INSTALL_DIR/secrets/admin.token if present,
# else $ADMIN_TOKEN env var. Token is masked in all output.

set -euo pipefail

log()  { printf '[smoke %s] %s\n' "$(date -u +%H:%M:%SZ)" "$*"; }
fail() { printf '[smoke FAIL] %s\n' "$*" >&2; }

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"

# A caller that names the ports (install.sh, as root) needs nothing from .env.
if [ -z "${MCP_MEMORY_PORT:-}" ] && [ -f "$REPO_ROOT/.env" ]; then
  set -a
  # shellcheck disable=SC1091
  . "$REPO_ROOT/.env"
  set +a
fi

: "${INSTALL_DIR:=/opt/gbrain}"
: "${MCP_BASE:=}"
: "${MCP_MEMORY_PORT:=8767}"
: "${MCP_RECALL_PORT:=8768}"
: "${MCP_SWARM_PORT:=8766}"
: "${ADMIN_TOKEN:=}"

# Load admin token from file if not set
if [ -z "$ADMIN_TOKEN" ] && [ -r "$INSTALL_DIR/secrets/admin.token" ]; then
  ADMIN_TOKEN="$(tr -d '\n' < "$INSTALL_DIR/secrets/admin.token")"
fi

if [ -z "$ADMIN_TOKEN" ]; then
  log "no admin token available — running unauthenticated (expect 401 from services)"
fi

# MCP_RESOLVE=host:443:127.0.0.1 reaches a domain gateway on this server.
: "${MCP_RESOLVE:=}"

# post URL BODY: the response, then __HTTP__:<code>. The header with the token
# goes through stdin: process arguments are visible to every user.
post() {
  local resolve=()
  [ -z "$MCP_RESOLVE" ] || resolve=(--resolve "$MCP_RESOLVE")
  if [ -n "$ADMIN_TOKEN" ]; then printf 'Authorization: Bearer %s\n' "$ADMIN_TOKEN"; fi \
    | curl -sS \
        --max-time 30 \
        -w '\n__HTTP__:%{http_code}' \
        -X POST "$1" \
        "${resolve[@]}" \
        -H "Content-Type: application/json" \
        -H "Accept: application/json, text/event-stream" \
        -H @- \
        -d "$2" 2>&1 || true
}

# Build endpoint list: domain mode or localhost ports
if [ -n "$MCP_BASE" ]; then
  ENDPOINTS=(
    "memory:${MCP_BASE}/memory/mcp"
    "recall:${MCP_BASE}/recall/mcp"
    "swarm:${MCP_BASE}/swarm/mcp"
  )
else
  ENDPOINTS=(
    "memory:http://127.0.0.1:${MCP_MEMORY_PORT}/mcp"
    "recall:http://127.0.0.1:${MCP_RECALL_PORT}/mcp"
    "swarm:http://127.0.0.1:${MCP_SWARM_PORT}/mcp"
  )
fi

failures=0
for ep in "${ENDPOINTS[@]}"; do
  name="${ep%%:*}"
  url="${ep#*:}"

  body='{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{}}'

  resp="$(post "$url" "$body")"

  http_code="${resp##*__HTTP__:}"
  payload="${resp%__HTTP__:*}"

  # Mask any accidental token echo
  masked_payload="$(printf '%s' "$payload" | sed 's/Bearer [A-Za-z0-9_-]\{20,\}/Bearer ***/g')"

  if [ "$http_code" != "200" ]; then
    fail "$name $url http=$http_code"
    printf '  response: %s\n' "$(printf '%s' "$masked_payload" | head -c 200)"
    failures=$((failures + 1))
    continue
  fi

  # Look for non-empty tools array — works for both SSE and plain JSON responses
  if printf '%s' "$payload" | grep -qE '"tools"\s*:\s*\['; then
    if printf '%s' "$payload" | grep -qE '"name"\s*:\s*"[^"]+"'; then
      log "$name OK ($url)"
      # A tool list comes without the model and the database; a search needs both.
      if [ "$name" = recall ]; then
        search="$(post "$url" '{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"recall","arguments":{"query":"install check","limit":1}}}')"
        if [ "${search##*__HTTP__:}" = 200 ] \
           && printf '%s' "$search" | grep -qE '"isError"\s*:\s*false'; then
          log "$name search OK"
        else
          fail "$name search does not work ($url)"
          printf '  response: %s\n' "$(printf '%s' "${search%__HTTP__:*}" | head -c 300)"
          failures=$((failures + 1))
        fi
      fi
    else
      fail "$name returned empty tools list ($url)"
      failures=$((failures + 1))
    fi
  else
    fail "$name response missing 'tools' field ($url)"
    printf '  response: %s\n' "$(printf '%s' "$masked_payload" | head -c 200)"
    failures=$((failures + 1))
  fi
done

if [ "$failures" -eq 0 ]; then
  log "all 3 services healthy"
  exit 0
fi

fail "$failures service(s) failed"
exit 1
