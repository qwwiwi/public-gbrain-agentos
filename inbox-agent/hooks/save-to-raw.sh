#!/usr/bin/env bash
set -euo pipefail

# inbox-agent dual-write hook
# Writes incoming forwards to:
#   1) Local MD: ${INBOX_AGENT_HOME}/raw/YYYY-MM/<type>/<slug>.md
#   2) Shared gbrain via memory-mcp.create_external_note
# Called by gateway. Args: $1=user_text $2=agent_response $3=source_tag
# Never blocks: exits 0 on partial failure. Stdout stays empty unless the note
# did not reach shared memory; then it holds a warning to show the user.

USER_TEXT="${1:-}"
AGENT_RESPONSE="${2:-}"
SOURCE_TAG="${3:-forward}"

[ -z "$USER_TEXT" ] && exit 0

: "${INBOX_AGENT_HOME:?INBOX_AGENT_HOME must be set, e.g. ~/.claude-lab/inbox-agent}"

RAW_BASE="${INBOX_AGENT_HOME}/raw"
LOG="${INBOX_AGENT_HOME}/logs/save-to-raw.log"
MCP_JSON="${INBOX_AGENT_HOME}/.claude/.mcp.json"

mkdir -p "$(dirname "$LOG")"

log() { echo "$(date -u +%FT%TZ) $*" >> "$LOG"; }

# The local copy exists, shared memory does not: log why, warn the user.
not_saved() {
    log "WARN: $*"
    echo "⚠️ Заметка не сохранена в общую память, осталась только копия на этом компьютере. Перешли её ещё раз позже. Причина записана в logs/save-to-raw.log."
    exit 0
}

TS=$(date +%s)
DATE_UTC=$(date -u +%Y-%m-%d)
MONTH=$(date -u +%Y-%m)

# Extract first URL
URL=$(echo "$USER_TEXT" | grep -oE 'https?://[^[:space:]]+' | head -1 || true)

# Classify
TYPE="text"
CATEGORY="reference"
TAGS_CSV="research"

if [[ "$URL" == *"youtube.com"* ]] || [[ "$URL" == *"youtu.be"* ]]; then
    TYPE="youtube"; CATEGORY="article"; TAGS_CSV="content,youtube"
elif [[ "$URL" == *"instagram.com"* ]]; then
    TYPE="instagram"; CATEGORY="article"; TAGS_CSV="instagram,content"
elif [[ "$URL" == *"twitter.com"* ]] || [[ "$URL" == *"x.com"* ]]; then
    TYPE="twitter"; CATEGORY="article"; TAGS_CSV="twitter,content"
elif [[ "$URL" == *"reddit.com"* ]]; then
    TYPE="web"; CATEGORY="reference"; TAGS_CSV="reddit,research"
elif [ -n "$URL" ]; then
    TYPE="web"; CATEGORY="reference"; TAGS_CSV="web,research"
else
    TYPE="text"; CATEGORY="learning"; TAGS_CSV="text,research"
fi

# Slug
if [ -n "$URL" ]; then
    SLUG=$(echo "$URL" | sed 's|https\?://||; s|www\.||; s|[^a-zA-Z0-9]|-|g; s|-\+|-|g; s|^-||; s|-$||' | cut -c1-60)
    DOMAIN=$(echo "$URL" | sed -E 's|https?://([^/]+).*|\1|' | sed 's|^www\.||')
    # A link with no Latin letter or digit: a stable name from the link itself.
    [ -n "$SLUG" ] || SLUG="link-$(printf '%s' "$URL" | cksum | cut -d' ' -f1)"
else
    SLUG="text-${TS}"
    DOMAIN=""
fi

# Title heuristic
case "$TYPE" in
    youtube|instagram|twitter)
        TITLE="Forward from ${DOMAIN}: ${SLUG}"
        ;;
    web)
        TITLE="${SLUG}"
        ;;
    text)
        # Cut by characters: `cut -c` counts bytes and splits non-Latin letters,
        # which the server then rejects.
        TITLE=$(printf '%s' "$USER_TEXT" | python3 -c "
import sys
text = sys.stdin.buffer.read().decode('utf-8', 'replace')
sys.stdout.buffer.write(text.replace('\n', ' ')[:80].encode('utf-8'))
")
        [ -z "$TITLE" ] && TITLE="text-${TS}"
        ;;
    *)
        TITLE="${SLUG}"
        ;;
esac

# Build tag JSON array from CSV
TAGS_JSON=$(echo "$TAGS_CSV" | python3 -c "
import sys, json
csv = sys.stdin.read().strip()
tags = [t.strip() for t in csv.split(',') if t.strip()]
print(json.dumps(tags))
")

# Body (markdown). Note: use *** as section separator, NOT --- (avoids breaking
# frontmatter strippers like compile.sh that match /^---$/).
BODY=$(cat <<BODY_EOF
## User forward
${USER_TEXT}

***

## Agent response
${AGENT_RESPONSE}
BODY_EOF
)

# 1) Local write
TARGET_DIR="$RAW_BASE/$MONTH/$TYPE"
mkdir -p "$TARGET_DIR"
TMP_FILE=$(mktemp)
trap 'rm -f "$TMP_FILE"' EXIT

# Frontmatter tags as YAML inline list
TAGS_YAML=$(echo "$TAGS_CSV" | python3 -c "
import sys
csv = sys.stdin.read().strip()
tags = [t.strip() for t in csv.split(',') if t.strip()]
print('[' + ', '.join(tags) + ']')
")

{
  echo "---"
  echo "source: ${URL:-text}"
  echo "type: ${TYPE}"
  echo "category: ${CATEGORY}"
  echo "tags: ${TAGS_YAML}"
  echo "date: ${DATE_UTC}"
  echo "ts: ${TS}"
  echo "source_tag: ${SOURCE_TAG}"
  echo "compiled: false"
  echo "---"
  echo ""
  echo "# ${TITLE}"
  echo ""
  echo "${BODY}"
} > "$TMP_FILE"

# A note without its clock lines and the compile flag: what makes it this note.
lasting_lines() {
    awk 'NR == 1 && $0 == "---" { fm = 1; print; next }
         fm && $0 == "---" { fm = 0 }
         fm && /^(ts|date|compiled):/ { next }
         { print }' "$1"
}

# Never write over another note: take the next free name. noclobber creates the
# file exclusively, so of two parallel forwards only one gets a name.
TARGET_FILE="$TARGET_DIR/${SLUG}.md"
NUMBER=1
until (set -o noclobber; cat "$TMP_FILE" > "$TARGET_FILE") 2>>"$LOG"; do
    if [ ! -e "$TARGET_FILE" ]; then
        echo "⚠️ Заметка не сохранена: не удалось записать файл на этом компьютере."
        exit 1
    fi
    # The same forward again: it is already here.
    [ "$(lasting_lines "$TARGET_FILE")" = "$(lasting_lines "$TMP_FILE")" ] && break
    NUMBER=$((NUMBER + 1))
    TARGET_FILE="$TARGET_DIR/${SLUG}-${NUMBER}.md"
done

log "local write ok: $TARGET_FILE (type=$TYPE)"

# 2) memory-mcp create_external_note (parallel, non-blocking)

if [ ! -f "$MCP_JSON" ]; then
    not_saved "no .mcp.json at $MCP_JSON; skipping gbrain write"
fi

# Extract bearer token (raw, without "Bearer " prefix). Re-add at curl call.
RAW_TOKEN=$(MCP_JSON_PATH="$MCP_JSON" python3 - <<'PY' 2>/dev/null || true
import json, os
try:
    with open(os.environ["MCP_JSON_PATH"]) as f:
        d = json.load(f)
    # Try common key names; first match wins.
    candidates = ["gbrain-memory", "memory", "memory-mcp"]
    auth = None
    for k in candidates:
        if k in d.get("mcpServers", {}):
            auth = d["mcpServers"][k]["headers"]["Authorization"]
            break
    if auth and auth.startswith("Bearer "):
        auth = auth[7:]
    if auth:
        print(auth)
except Exception:
    pass
PY
)

if [ -z "$RAW_TOKEN" ]; then
    not_saved "failed to extract memory-mcp bearer; skipping gbrain"
fi

# MCP_URL overrides; by default use the address install-local.sh put in .mcp.json.
if [ -z "${MCP_URL:-}" ]; then
    MCP_URL=$(MCP_JSON_PATH="$MCP_JSON" python3 - <<'PY' 2>>"$LOG" || true
import json, os
with open(os.environ["MCP_JSON_PATH"]) as f:
    servers = json.load(f).get("mcpServers", {})
for k in ["gbrain-memory", "memory", "memory-mcp"]:
    if k in servers:
        print(servers[k]["url"])
        break
PY
)
fi

if [ -z "$MCP_URL" ]; then
    not_saved "no memory-mcp url in $MCP_JSON and MCP_URL unset; skipping gbrain"
fi

# Build JSON-RPC payload (proper escaping via python with env vars)
PAYLOAD=$(URL_E="$URL" TYPE_E="$TYPE" TITLE_E="$TITLE" BODY_E="$BODY" TAGS_JSON_E="$TAGS_JSON" python3 <<'PY'
import json, os
payload = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "tools/call",
    "params": {
        "name": "create_external_note",
        "arguments": {
            "source": os.environ["TYPE_E"],
            "url": os.environ["URL_E"],
            "title": os.environ["TITLE_E"],
            "body": os.environ["BODY_E"],
            "tags": json.loads(os.environ["TAGS_JSON_E"]),
        }
    }
}
print(json.dumps(payload))
PY
)

if [ -z "$PAYLOAD" ]; then
    not_saved "failed to build memory-mcp payload"
fi

# Initialize session, then call tools/call. memory-mcp is streamable-http.
# Capture response (SSE or JSON) and check the result.
# The token goes through stdin: process arguments are visible to every user.
RESPONSE=$(printf 'Authorization: Bearer %s\n' "$RAW_TOKEN" | curl -sS -m 15 -X POST "$MCP_URL" \
    -H @- \
    -H "Content-Type: application/json" \
    -H "Accept: application/json, text/event-stream" \
    --data "$PAYLOAD" 2>>"$LOG") || not_saved "memory-mcp curl failed for $SLUG"

# A failed tool answers HTTP 200 with result.isError, so only a result without
# it counts as saved. The body is JSON or an SSE "data:" line.
if ! printf '%s' "$RESPONSE" | python3 -c '
import json, sys
text = sys.stdin.buffer.read().decode("utf-8", "replace")
lines = [l[5:] for l in text.split("\n") if l.startswith("data:")] or [text]
for line in lines:
    try:
        message = json.loads(line)
    except ValueError:
        continue
    result = message.get("result") if isinstance(message, dict) else None
    if isinstance(result, dict) and not result.get("isError"):
        sys.exit(0)
sys.exit(1)
'; then
    # Sanitize: don't log token, but log error body trimmed
    ERR_SNIPPET=$(echo "$RESPONSE" | tr '\n' ' ' | cut -c1-500)
    not_saved "memory-mcp error for $SLUG: $ERR_SNIPPET"
fi

log "gbrain write ok: $SLUG (type=$TYPE)"
exit 0
