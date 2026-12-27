#!/usr/bin/env bash
# install-local.sh — set up the inbox-agent on a developer machine (Mac or Linux).
#
# Usage:
#   bash scripts/install-local.sh
#
# Steps:
#   1. Create ~/.claude-lab/your-agent/ skeleton
#   2. Copy inbox-agent/ tree
#   3. Render .mcp.json from the local .env
#   4. Prompt for BotFather token (or read $TELEGRAM_BOT_TOKEN env)
#   5. Install crontab entries (optional, with confirmation)

set -euo pipefail

log()  { printf '[install-local %s] %s\n' "$(date -u +%H:%M:%SZ)" "$*"; }
die()  { printf '[install-local ERROR] %s\n' "$*" >&2; exit 1; }

# Everything made here is for this user only: it holds tokens and private notes.
umask 077

# private_file PATH: exists with mode 600 before a secret is written to it.
private_file() { : >> "$1"; chmod 600 "$1"; }

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$REPO_ROOT"

if [ -f "$REPO_ROOT/.env" ]; then
  set -a
  # shellcheck disable=SC1091
  . "$REPO_ROOT/.env"
  set +a
fi

: "${INBOX_AGENT_HOME:=$HOME/.claude-lab/inbox-agent}"
: "${MCP_HOST:=}"
: "${INBOX_BEARER:=}"
: "${TELEGRAM_BOT_TOKEN:=}"
: "${PRINCE_CHAT_ID:=}"

log "INBOX_AGENT_HOME=$INBOX_AGENT_HOME"

if [ ! -d "$REPO_ROOT/inbox-agent" ]; then
  die "$REPO_ROOT/inbox-agent does not exist — Batch B not landed yet?"
fi

mkdir -p \
  "$INBOX_AGENT_HOME" \
  "$INBOX_AGENT_HOME/.claude" \
  "$INBOX_AGENT_HOME/hooks" \
  "$INBOX_AGENT_HOME/scripts" \
  "$INBOX_AGENT_HOME/config" \
  "$INBOX_AGENT_HOME/prompts" \
  "$INBOX_AGENT_HOME/raw" \
  "$INBOX_AGENT_HOME/compiled" \
  "$INBOX_AGENT_HOME/logs"

# ---------------------------------------------------------------------------
# Copy skeleton (don't overwrite hand-edited files)
# ---------------------------------------------------------------------------

log "copying inbox-agent skeleton"

if command -v rsync >/dev/null 2>&1; then
  rsync -a --ignore-existing "$REPO_ROOT/inbox-agent/" "$INBOX_AGENT_HOME/"
else
  cp -an "$REPO_ROOT/inbox-agent/." "$INBOX_AGENT_HOME/"
fi

chmod +x "$INBOX_AGENT_HOME"/hooks/*.sh 2>/dev/null || true
chmod +x "$INBOX_AGENT_HOME"/scripts/*.sh 2>/dev/null || true

# ---------------------------------------------------------------------------
# .mcp.json render
# ---------------------------------------------------------------------------

MCP_JSON_TPL="$INBOX_AGENT_HOME/config/.mcp.json.template"
MCP_JSON_OUT="$INBOX_AGENT_HOME/.claude/.mcp.json"

# A connection that has an address and a token. It is kept when neither value is
# given again: the token was shown once and is rarely at hand on an upgrade.
connection_is_complete() {
  [ -f "$1" ] && grep -q '"url": "http' "$1" && grep -q '"Bearer [^"]' "$1"
}

if [ ! -f "$MCP_JSON_TPL" ]; then
  log "WARNING: $MCP_JSON_TPL missing — skip .mcp.json render"
elif [ -z "$MCP_HOST$INBOX_BEARER" ] && connection_is_complete "$MCP_JSON_OUT"; then
  chmod 600 "$MCP_JSON_OUT"
  log "keeping the connection in $MCP_JSON_OUT (to replace it, set MCP_HOST and INBOX_BEARER)"
else
  if [ -z "$MCP_HOST" ]; then
    read -r -p "MCP host base URL (https://mcp.example.com; without a domain http://127.0.0.1:8765 via SSH tunnel): " MCP_HOST
  fi
  if [ -z "$INBOX_BEARER" ]; then
    read -r -p "Bearer token for inbox-agent (one token, used for memory/recall/swarm): " INBOX_BEARER
  fi

  if [ -n "$MCP_HOST" ] && [ -n "$INBOX_BEARER" ]; then
    mkdir -p "$INBOX_AGENT_HOME/.claude"
    private_file "$MCP_JSON_OUT"
    # shellcheck disable=SC2016
    # envsubst whitelist must be a literal string with $VAR placeholders.
    MCP_HOST="$MCP_HOST" INBOX_BEARER="$INBOX_BEARER" \
      envsubst '${MCP_HOST} ${INBOX_BEARER}' < "$MCP_JSON_TPL" > "$MCP_JSON_OUT"
    log "rendered $MCP_JSON_OUT"
  else
    log "WARNING: no address or token: $MCP_JSON_OUT not written, run this script again with both"
  fi
fi

# ---------------------------------------------------------------------------
# Telegram bot token
# ---------------------------------------------------------------------------

SECRETS_DIR="$INBOX_AGENT_HOME/secrets"
mkdir -p "$SECRETS_DIR"
chmod 700 "$SECRETS_DIR"

if [ -z "$TELEGRAM_BOT_TOKEN" ]; then
  echo
  echo "You need a Telegram bot for the inbox-agent."
  echo "  1. Open https://t.me/BotFather"
  echo "  2. /newbot, name it, copy the HTTP API token."
  echo
  read -r -p "Paste bot token (or leave empty to skip): " TELEGRAM_BOT_TOKEN
fi

if [ -n "$TELEGRAM_BOT_TOKEN" ]; then
  private_file "$SECRETS_DIR/telegram-bot-token"
  printf '%s\n' "$TELEGRAM_BOT_TOKEN" > "$SECRETS_DIR/telegram-bot-token"
  log "telegram bot token saved to $SECRETS_DIR/telegram-bot-token"
fi

# The bot reads this file itself, however it is started.
ENV_FILE="$INBOX_AGENT_HOME/.env"
private_file "$ENV_FILE"
# Read the saved value the way bot.py does: "export", quotes, a trailing comment.
ID_LINE='^[[:space:]]*(export )?PRINCE_CHAT_ID='
if [ -z "$PRINCE_CHAT_ID" ]; then
  PRINCE_CHAT_ID="$(sed -nE "s/$ID_LINE//p" "$ENV_FILE" | sed -e 's/\r$//' -e 's/ #.*$//' \
    -e "s/^[[:space:]\"']*//" -e "s/[[:space:]\"']*$//" -e '/^$/d' | head -n 1)"
fi
if [ -z "$PRINCE_CHAT_ID" ]; then
  read -r -p "Your Telegram chat id (numeric, where digests will arrive): " PRINCE_CHAT_ID
fi

if [ -n "$PRINCE_CHAT_ID" ]; then
  [[ "$PRINCE_CHAT_ID" =~ ^[0-9]+$ ]] \
    || die "PRINCE_CHAT_ID must be your numeric Telegram id (ask @userinfobot), not a user name. Fix it in $ENV_FILE"
  # One line for it, however often this script runs.
  others="$(grep -Ev "$ID_LINE" "$ENV_FILE" || true)"
  # Written next to it and renamed: an interrupted run leaves the keys whole.
  target="$ENV_FILE" # a linked file is replaced where it is, the link stays
  while [ -L "$target" ]; do
    link="$(readlink "$target")"
    case "$link" in /*) target="$link" ;; *) target="$(dirname "$target")/$link" ;; esac
  done
  staged="$(mktemp "$target.XXXXXX")" # mktemp makes it mode 0600
  trap 'rm -f "$staged"' EXIT
  {
    [ -z "$others" ] || printf '%s\n' "$others"
    printf 'PRINCE_CHAT_ID=%s\n' "$PRINCE_CHAT_ID"
  } > "$staged"
  mv -f "$staged" "$target"
  trap - EXIT
  log "PRINCE_CHAT_ID saved to $ENV_FILE"
else
  log "WARNING: no PRINCE_CHAT_ID: the bot will not start until it is in $ENV_FILE"
fi

# ---------------------------------------------------------------------------
# The bot's own Python environment
# ---------------------------------------------------------------------------

VENV="$INBOX_AGENT_HOME/.venv"
log "installing the bot's Python packages into $VENV"
if [ ! -x "$VENV/bin/pip" ]; then
  python3 -m venv "$VENV" \
    || die "could not create $VENV. On Ubuntu/Debian: sudo apt install python3-venv, then run this again"
fi
"$VENV/bin/pip" install -r "$REPO_ROOT/inbox-agent/requirements.txt" \
  || die "could not install the bot's packages (the reason is above); run this script again"

# ---------------------------------------------------------------------------
# Crontab (opt-in)
# ---------------------------------------------------------------------------

CRON_TPL="$INBOX_AGENT_HOME/scripts/crontab.example"
CRON_ID='__YOUR_TG_USER_ID__|<YOUR_TG_USER_ID>' # the second: copies made earlier
if [ -f "$CRON_TPL" ] && [ -n "$PRINCE_CHAT_ID" ]; then
  filled="$(sed -E "s/$CRON_ID/$PRINCE_CHAT_ID/g; s/(PRINCE_CHAT_ID=)[0-9]+/\\1$PRINCE_CHAT_ID/g" "$CRON_TPL")"
  printf '%s\n' "$filled" > "$CRON_TPL"
fi
if [ -f "$CRON_TPL" ] && grep -Eq "$CRON_ID" "$CRON_TPL"; then
  log "crontab not installed: $CRON_TPL still needs your Telegram id. Put PRINCE_CHAT_ID into $ENV_FILE and run this script again"
elif [ -f "$CRON_TPL" ]; then
  echo
  echo "Crontab template at $CRON_TPL:"
  echo "---"
  cat "$CRON_TPL"
  echo "---"
  read -r -p "Install these cron entries now? [y/N] " ans
  case "$ans" in
    y|Y|yes)
      tmp="$(mktemp)"
      crontab -l 2>/dev/null > "$tmp" || true
      # Idempotent: a line already there, or there with another id, is replaced.
      while IFS= read -r line; do
        [ -z "$line" ] && continue
        [[ "$line" =~ ^# ]] && continue
        others="$(awk -v want="$line" '
          function key(s) { sub(/PRINCE_CHAT_ID=[^ ]+/, "PRINCE_CHAT_ID=", s); return s }
          key($0) != key(want)' "$tmp")"
        {
          [ -z "$others" ] || printf '%s\n' "$others"
          printf '%s\n' "$line"
        } > "$tmp"
      done < "$CRON_TPL"
      crontab "$tmp"
      rm -f "$tmp"
      log "crontab installed"
      ;;
    *)
      log "crontab skipped — install manually with: crontab -e"
      ;;
  esac
fi

log "local setup done. Workspace: $INBOX_AGENT_HOME"
