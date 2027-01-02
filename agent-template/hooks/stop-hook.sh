#!/usr/bin/env bash
set -euo pipefail

# sdk-guard: skip when running as Agent SDK child to prevent recursion (issue #143)
if [ "${CLAUDE_SDK_CHILD:-0}" = "1" ]; then
    exit 0
fi

# Stop hook -- runs at the end of each Claude Code turn.
# Appends the first 200 characters of the answer to core/hot/recent.md. With
# STOP_HOOK_VERBOSE=1 also the whole event, one JSON line per turn, to
# logs/verbose-YYYY-MM-DD.jsonl.
#
# recent.md is sent to the shared brain as a search query and loaded into later
# sessions, so keys and passwords are hidden first, by redact.py next to this
# file. Without redact.py no text is saved.
#
# Claude Code passes JSON on stdin describing the stopped turn. We do not block
# the harness: any failure exits 0.
#
# Wire via templates/settings.json.template (Stop hook).

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
WS="${AGENT_WORKSPACE:-$(cd "$SCRIPT_DIR/.." && pwd)}"
AGENT_ID="${AGENT_ID:-$(basename "$(dirname "$WS")")}"
HOT="$WS/core/hot/recent.md"
LOGDIR="$WS/logs"
HOOK_LOG="$LOGDIR/hooks.log"
DAY=$(date -u +%Y-%m-%d)
VERBOSE_LOG="$LOGDIR/verbose-${DAY}.jsonl"
export REDACT_DIR="$SCRIPT_DIR"

mkdir -p "$(dirname "$HOT")" "$LOGDIR"
touch "$HOT" "$HOOK_LOG"

log() { echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) [stop-hook] $1" >> "$HOOK_LOG"; }

# Read stdin (may be empty if invoked manually)
PAYLOAD=$(cat || true)

# sdk-guard: skip when payload signals an Agent SDK child entrypoint
if [ -n "$PAYLOAD" ]; then
    if python3 -c "import json,sys; d=json.loads(sys.argv[1] or '{}'); sys.exit(0 if d.get('entrypoint')=='sdk-ts' else 1)" "$PAYLOAD" 2>/dev/null; then
        log "sdk-guard: entrypoint=sdk-ts, skipping"
        exit 0
    fi
fi

if [ -z "$PAYLOAD" ]; then
    log "no stdin payload; nothing to record"
    exit 0
fi

TS=$(date -u +%Y-%m-%d\ %H:%M)
ISO=$(date -u +%Y-%m-%dT%H:%M:%SZ)

# Verbose: append the event (one JSON object per line). If it's not valid JSON,
# wrap it in a minimal envelope so the file stays JSONL-parseable.
SAFE_LINE=""
if [ "${STOP_HOOK_VERBOSE:-0}" = "1" ]; then
SAFE_LINE=$(PAYLOAD_E="$PAYLOAD" ISO_E="$ISO" AGENT_E="$AGENT_ID" python3 - <<'PY' 2>>"$HOOK_LOG"
import json, os, sys
sys.path.insert(0, os.environ["REDACT_DIR"])
from redact import redact
raw = os.environ["PAYLOAD_E"]
iso = os.environ["ISO_E"]
agent = os.environ["AGENT_E"]
try:
    obj = json.loads(raw)
    obj.setdefault("_ts", iso)
    obj.setdefault("_agent", agent)
    print(json.dumps(redact(obj), ensure_ascii=False))
except Exception:
    print(json.dumps({"_ts": iso, "_agent": agent, "raw": redact(raw)}, ensure_ascii=False))
PY
) || SAFE_LINE=""
fi

if [ -n "$SAFE_LINE" ]; then
    ( umask 077; printf '%s\n' "$SAFE_LINE" >> "$VERBOSE_LOG" )
fi

# HOT snippet (200 chars). Try to extract a textual field; fall back to raw.
SNIPPET=$(PAYLOAD_E="$PAYLOAD" python3 - <<'PY' 2>/dev/null
import json, os, sys
sys.path.insert(0, os.environ["REDACT_DIR"])
try:
    from redact import redact
except ImportError:
    print("(turn ended; text not saved: hooks/redact.py is missing)")
    sys.exit()
raw = os.environ["PAYLOAD_E"]
text = ""
try:
    obj = json.loads(raw)
    for key in ("last_assistant_message", "assistant_response", "summary", "last_message", "transcript", "text"):
        v = obj.get(key)
        if isinstance(v, str) and v.strip():
            text = v.strip()
            break
    if not text and isinstance(obj.get("messages"), list):
        for m in reversed(obj["messages"]):
            if isinstance(m, dict) and isinstance(m.get("content"), str):
                text = m["content"].strip()
                break
except Exception:
    text = raw.strip()
# Before the cut: half of a key is not recognisable any more.
print(redact(text).replace("\n", " ")[:200])
PY
) || SNIPPET=""

[ -z "$SNIPPET" ] && SNIPPET="(turn ended; no text)"

{
    echo ""
    echo "### ${TS} [stop-hook]"
    echo ""
    echo "${SNIPPET}"
} >> "$HOT"

log "appended snippet (len=${#SNIPPET})${SAFE_LINE:+ and verbose line}"
exit 0
