#!/usr/bin/env bash
# sanitize-check.sh — fail if something private leaked into the public distro.
#
# Run before `git commit -a` and as a pre-publish gate.
#
# This file holds only generic patterns: key and token shapes, private network
# addresses, home directories, legacy env-var names. The names of your own
# servers, people and projects must not be written in a public repository.
# Keep them in a private list, one extended regular expression per line
# (case-insensitive, '#' starts a comment):
#   - $SANITIZE_PRIVATE_LIST=/path/to/list, or
#   - .sanitize-private in the repository root (ignored by git).
#
# Exit codes: 0 clean, 1 something found, 2 the check itself could not run.

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$REPO_ROOT"

PRIVATE_DEFAULT=".sanitize-private"

# Not scanned: caches, and local files that hold secrets and are never committed.
EXCLUDES=(
  --exclude-dir=.git
  --exclude-dir=.venv
  --exclude-dir=__pycache__
  --exclude-dir=.pytest_cache
  --exclude-dir=node_modules
  --exclude-dir=sources
  --exclude-dir=secrets
  --exclude=*.pyc
  --exclude=*.bak
  --exclude=.env
  --exclude=.env.local
  --exclude=sanitize-check.sh
  "--exclude=$PRIVATE_DEFAULT"
)

# Print matching lines. "No match" is fine; a grep that failed is not a pass.
scan() {
  local status=0
  # The caller's --include options come first: grep lets the last match win.
  grep -REI "$@" "${EXCLUDES[@]}" . || status=$?
  if [ "$status" -gt 1 ]; then
    echo "[sanitize] grep failed (status $status): the tree was NOT fully checked" >&2
    exit 2
  fi
}

fail() {
  printf 'sanitize-check FAILED — %s:\n\n%s\n\n' "$1" "$2" >&2
  [ -z "${3:-}" ] || printf '%s\n' "$3" >&2
  exit 1
}

# --- private list -----------------------------------------------------------
private_list="${SANITIZE_PRIVATE_LIST:-}"
if [ -n "$private_list" ] && [ ! -r "$private_list" ]; then
  echo "[sanitize] SANITIZE_PRIVATE_LIST points to a file that cannot be read: $private_list" >&2
  exit 2
fi
if [ -z "$private_list" ] && [ -f "$PRIVATE_DEFAULT" ]; then
  private_list="$PRIVATE_DEFAULT"
fi

private_patterns=""
if [ -n "$private_list" ]; then
  # An empty line would match everything, so blanks and comments are dropped.
  private_patterns="$(sed -e 's/[[:space:]]*$//' -e '/^[[:space:]]*#/d' -e '/^$/d' "$private_list")"
fi

if [ -n "$private_patterns" ]; then
  status=0
  printf 'x\n' | grep -Eif <(printf '%s\n' "$private_patterns") >/dev/null || status=$?
  if [ "$status" -gt 1 ]; then
    echo "[sanitize] the private list $private_list has an invalid regular expression" >&2
    exit 2
  fi
  matches="$(scan -ni -f <(printf '%s\n' "$private_patterns"))"
  [ -z "$matches" ] || fail "names from the private list are present" "$matches"
fi

# --- private network addresses ----------------------------------------------
# 10/8, 172.16/12, 192.168/16 and 100.64/10 (Tailscale). A range written as a
# network (ending in ".0/NN") is documentation, not somebody's server.
_OCTET='\.[0-9]{1,3}'
PRIVATE_IP="(^|[^0-9.])(10${_OCTET}|192\.168|172\.(1[6-9]|2[0-9]|3[01])|100\.(6[4-9]|[7-9][0-9]|1[01][0-9]|12[0-7]))${_OCTET}${_OCTET}(/[0-9]+)?"
matches="$(scan -no "$PRIVATE_IP" | { grep -Ev '\.0/[0-9]+$' || true; })"
[ -z "$matches" ] || fail "private network addresses are present" "$matches" \
  "Use a placeholder such as <server-ip>."

# --- home directories -------------------------------------------------------
# A real account name in a path. Placeholders used by the docs are allowed.
HOME_DIR='(/home|/Users)/[A-Za-z0-9_][A-Za-z0-9_-]*'
PLACEHOLDERS='(YOUR_USER|YOU|you|user|youruser|username|USERNAME|agent|hermes|gbrain)'
matches="$(scan -no "$HOME_DIR" | { grep -Ev ":(/home|/Users)/${PLACEHOLDERS}\$" || true; })"
[ -z "$matches" ] || fail "home directories of real accounts are present" "$matches" \
  "Use \$HOME or a placeholder such as /home/YOUR_USER."

# --- legacy env-var names ----------------------------------------------------
# Canonical names: PG_DATABASE, PG_PASSWORD, MCP_MEMORY_PORT, MCP_RECALL_PORT,
# MCP_SWARM_PORT, VAULT_ROOT.
CODE_FILES=(
  --include='*.py' --include='*.sh' --include='*.template'
  --include='*.example' --include='*.toml' --include='*.md'
)
LEGACY_ENV='\b(PG_DB|MCP_PORT_MEMORY|MCP_PORT_RECALL|MCP_PORT_SWARM|VAULT_DIR)\b'
matches="$(scan -n "${CODE_FILES[@]}" "$LEGACY_ENV")"
[ -z "$matches" ] || fail "legacy env-var names are present" "$matches" \
  "Canonical names: PG_DATABASE, MCP_MEMORY_PORT, MCP_RECALL_PORT, MCP_SWARM_PORT, VAULT_ROOT"

# --- hardcoded keys and tokens, by shape -------------------------------------
_S_GROQ='gsk_[A-Za-z0-9]{40,}'
_S_OPENAI='sk-[A-Za-z0-9_-]{40,}'
_S_STRIPE='sk_live_[A-Za-z0-9]{20,}'
_S_SLACK='xoxb-[0-9A-Za-z-]{40,}'
_S_GITHUB='(ghp_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{40,})'
_S_GOOGLE='AIza[A-Za-z0-9_-]{30,}'
_S_AWS='AKIA[A-Z0-9]{16}'
_S_TELEGRAM_BOT='[0-9]{8,12}:[A-Za-z0-9_-]{30,}'
_S_PRIVATE_KEY='BEGIN [A-Z ]*PRIVATE KEY'
SECRET_PATTERNS="(${_S_GROQ}|${_S_OPENAI}|${_S_STRIPE}|${_S_SLACK}|${_S_GITHUB}|${_S_GOOGLE}|${_S_AWS}|${_S_TELEGRAM_BOT}|${_S_PRIVATE_KEY})"
matches="$(scan -n "$SECRET_PATTERNS")"
[ -z "$matches" ] || fail "hardcoded secret(s) detected" "$matches" \
  "Read it from an env var or from a file under secrets/ instead."

if [ -n "$private_patterns" ]; then
  echo "sanitize-check OK — generic patterns and the private list: nothing found"
else
  echo "sanitize-check OK — generic patterns: nothing found"
  echo "[sanitize] private list NOT checked: no names in $PRIVATE_DEFAULT or \$SANITIZE_PRIVATE_LIST."
fi
