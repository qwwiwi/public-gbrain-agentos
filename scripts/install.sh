#!/usr/bin/env bash
# install.sh — gbrain bootstrap for a fresh Ubuntu 22.04 or 24.04 LTS VPS.
#
# Usage:
#   sudo bash scripts/install.sh
#
# Reads configuration from .env (or environment). Idempotent: re-running is safe,
# and settings already saved on the server are kept.
# See README.md for the full deployment guide.

set -euo pipefail
set -o pipefail

# ---------------------------------------------------------------------------
# 0. Logging helpers
# ---------------------------------------------------------------------------

log()  { printf '[install %s] %s\n' "$(date -u +%H:%M:%SZ)" "$*"; }
die()  { printf '[install ERROR] %s\n' "$*" >&2; exit 1; }
note() { printf '\n=== %s ===\n' "$*"; }

# A new server installs its own updates in the first minutes and holds apt's
# locks. Every apt-get below waits for the package lock. That option does not
# cover the package-list lock of "update", so update is tried again.
apt-get() {
  local try=1
  until command apt-get -o DPkg::Lock::Timeout=600 "$@"; do
    [ "$1" = update ] && [ "$try" -lt 30 ] || return 1
    log "apt-get update failed, the server may still be updating itself. Trying again in 10 s ($try of 29)"
    try=$((try + 1))
    sleep 10
  done
}

# The saved files are read, never executed: their owner is the service user and
# this script runs as root.

# The last value of KEY in secrets.env (systemd syntax), without quotes.
saved_env() {
  [ -f "$1" ] || return 0
  sed -n "s/^[[:space:]]*$2=//p" "$1" | tail -n 1 \
    | sed -e 's/\r$//' -e 's/^"\(.*\)"$/\1/' -e "s/^'\(.*\)'\$/\1/"
}

# The same for a .env file, which also allows "export" and trailing comments.
dotenv_value() {
  [ -f "$1" ] || return 0
  sed -n "s/^[[:space:]]*\(export[[:space:]]\{1,\}\)\{0,1\}$2=//p" "$1" | tail -n 1 \
    | sed -e 's/\r$//' -e 's/^"\([^"]*\)".*$/\1/' -e t -e "s/^'\([^']*\)'.*\$/\1/" -e t \
        -e 's/[[:space:]]\{1,\}#.*$//' -e 's/[[:space:]]*$//'
}

# keep_saved READER FILE KEY...: a value this server already has wins.
keep_saved() {
  local reader="$1" file="$2" key saved
  shift 2
  for key in "$@"; do
    saved="$("$reader" "$file" "$key")"
    [ -n "$saved" ] || continue
    if [ -n "${!key:-}" ] && [ "${!key}" != "$saved" ]; then
      log "WARNING: $key is already set in $file and is kept; edit that file to change it"
    fi
    printf -v "$key" '%s' "$saved"
  done
}

# add_missing FILE KEY VALUE: append, unless KEY already has a value there. An
# empty line for KEY is replaced: readers disagree on which of two lines wins.
add_missing() {
  if grep -q "^[[:space:]]*$2=" "$1"; then
    if [ -z "$3" ] || [ -n "$(saved_env "$1" "$2")" ]; then return 0; fi
    sed -i "/^[[:space:]]*$2=[[:space:]]*$/d" "$1"
  fi
  if [ -s "$1" ] && [ -n "$(tail -c 1 "$1")" ]; then echo >> "$1"; fi
  printf '%s=%s\n' "$2" "$3" >> "$1"
}

# The version of the code in a folder; empty when it has no VERSION file.
code_version() {
  if [ -r "$1/VERSION" ]; then head -n 1 "$1/VERSION"; fi
}

# The public address in a gateway file made before 0.2.0; nothing for a newer
# one. That version wrote "mcp." in front of DOMAIN itself, and in braces
# ("mcp.{example.com}"), which could not work until somebody took them out.
old_gateway_address() {
  [ -f "$1" ] || return 0
  if grep -q '^# DOMAIN is the full host name' "$1"; then return 0; fi
  sed -n 's/^\([^[:space:]#(]\{1,\}\)[[:space:]]*{$/\1/p' "$1" | head -n 1 \
    | sed -e 's|^https://||' -e 's/^mcp\.{\(mcp\..*\)}$/\1/' -e 's/[{}]//g'
}

# save_env FILE OWNER KEY=VALUE...: add the missing keys to a private copy next
# to FILE, then rename it over FILE: nobody ever sees half a file. KEY:=VALUE
# replaces the saved value.
save_env() (
  target="$(realpath -m "$1")" owner="$2"
  shift 2
  staged="$(mktemp "$target.XXXXXX")" # mktemp makes it mode 0600
  trap 'rm -f "$staged"' EXIT
  [ ! -f "$target" ] || cat "$target" > "$staged"
  for pair in "$@"; do
    key="${pair%%=*}"
    if [ "$key" != "${key%:}" ]; then
      key="${key%:}" pair="${key%:}=${pair#*=}"
      sed -i "/^[[:space:]]*\(export[[:space:]]\{1,\}\)\{0,1\}$key=/d" "$staged"
    fi
    add_missing "$staged" "${pair%%=*}" "${pair#*=}"
  done
  chown "$owner":"$owner" "$staged"
  mv -f "$staged" "$target"
)

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$REPO_ROOT"

# ---------------------------------------------------------------------------
# 1. Platform check
# ---------------------------------------------------------------------------

note "1. Platform check"

if [ ! -r /etc/os-release ]; then
  die "cannot read /etc/os-release — this script supports Ubuntu 22.04 and 24.04 LTS only"
fi
# shellcheck disable=SC1091
. /etc/os-release
if [ "${ID:-}" != "ubuntu" ] || { [ "${VERSION_ID:-}" != "22.04" ] && [ "${VERSION_ID:-}" != "24.04" ]; }; then
  die "unsupported platform: ID=${ID:-?} VERSION_ID=${VERSION_ID:-?} (need ubuntu 22.04 or 24.04)"
fi
log "platform ok: ubuntu ${VERSION_ID}"

if [ "$(id -u)" -ne 0 ]; then
  die "must run as root (sudo bash scripts/install.sh)"
fi

# ---------------------------------------------------------------------------
# 2. Load .env
# ---------------------------------------------------------------------------

note "2. Loading .env"

if [ -f "$REPO_ROOT/.env" ]; then
  set -a
  # shellcheck disable=SC1091
  . "$REPO_ROOT/.env"
  set +a
  log ".env loaded"
else
  log ".env not present, falling back to environment + defaults"
fi

# Canonical env var names (single source of truth).
: "${INSTALL_DIR:=/opt/gbrain}"
: "${SERVICE_USER:=gbrain}"
: "${ETC_DIR:=/etc/gbrain}"

# A repeat run works with what the server already uses. secrets.env comes last:
# it is what the services read. When .env above is the installed one, it is
# already loaded.
if ! [ "$REPO_ROOT/.env" -ef "$INSTALL_DIR/.env" ]; then
  keep_saved dotenv_value "$INSTALL_DIR/.env" \
    PG_HOST PG_PORT PG_DATABASE PG_USER PG_PASSWORD VAULT_ROOT \
    MCP_MEMORY_PORT MCP_RECALL_PORT MCP_SWARM_PORT DOMAIN ACME_EMAIL
fi
keep_saved saved_env "$ETC_DIR/secrets.env" \
  PG_HOST PG_PORT PG_DATABASE PG_USER PG_PASSWORD VAULT_ROOT
: "${LOG_DIR:=/var/log/gbrain}"
: "${STATE_DIR:=/var/lib/gbrain}"
: "${PG_HOST:=/var/run/postgresql}"
: "${PG_PORT:=5432}"
: "${PG_DATABASE:=gbrain}"
: "${PG_USER:=gbrain}"
: "${PG_PASSWORD:=}"
: "${MCP_MEMORY_PORT:=8767}"
: "${MCP_RECALL_PORT:=8768}"
: "${MCP_SWARM_PORT:=8766}"
: "${VAULT_ROOT:=$INSTALL_DIR/vault}"
: "${DOMAIN:=}"
: "${ACME_EMAIL:=}"

# Before 0.2.0 DOMAIN was "example.com" for the address mcp.example.com. Agents
# have that address saved, so it is kept. The file on this server tells which
# address is in use; that version did not save DOMAIN here.
OLD_GATEWAY=/etc/caddy/Caddyfile.d/gbrain.caddy
DOMAIN_CHANGED=""
old_address="$(old_gateway_address "$OLD_GATEWAY")"
if [ -n "$DOMAIN" ] && [ "$old_address" = "mcp.$DOMAIN" ]; then
  log "DOMAIN=$DOMAIN is the old way to write it. Saved as $old_address: your agents keep their address"
  DOMAIN="$old_address" DOMAIN_CHANGED=yes
elif [ -z "$DOMAIN" ] && [ -n "$old_address" ] && grep -q '@memory path /memory/' "$OLD_GATEWAY"; then
  old_email="$(sed -n 's/^[[:space:]]*tls[[:space:]]\{1,\}{\{0,1\}\([^[:space:]{}]*@[^[:space:]{}]*\)}\{0,1\}$/\1/p' "$OLD_GATEWAY" | head -n 1)"
  if [ -n "${ACME_EMAIL:-$old_email}" ]; then
    DOMAIN="$old_address" ACME_EMAIL="${ACME_EMAIL:-$old_email}"
    log "DOMAIN=$DOMAIN and ACME_EMAIL are taken from $OLD_GATEWAY"
  fi
fi

# Not named VERSION: /etc/os-release sets that one to the Ubuntu version.
new_version="$(code_version "$REPO_ROOT")"
old_version="$(code_version "$INSTALL_DIR")"
log "gbrain ${new_version:-unknown} (on this server now: ${old_version:-none, or older than 0.2.0})"
log "INSTALL_DIR=$INSTALL_DIR SERVICE_USER=$SERVICE_USER"
log "PG_DATABASE=$PG_DATABASE PG_USER=$PG_USER"
log "DOMAIN=${DOMAIN:-<unset>}"

# ---------------------------------------------------------------------------
# 3. apt packages (Postgres 16 + pgvector from apt.postgresql.org)
# ---------------------------------------------------------------------------

note "3. apt packages"

export DEBIAN_FRONTEND=noninteractive

log "a new server first installs its own updates: while apt is busy, the installer waits (this can take 10 minutes or more)"
apt-get update -y

# python3.11 from deadsnakes on 22.04
if ! command -v python3.11 >/dev/null 2>&1; then
  log "installing python3.11 (deadsnakes)"
  apt-get install -y software-properties-common
  add-apt-repository -y ppa:deadsnakes/ppa
  apt-get update -y
fi

# Postgres 16 from apt.postgresql.org (Ubuntu 22.04 universe only has 14).
# pgvector for PG 16 is in the same repo as postgresql-16-pgvector.
if [ ! -f /etc/apt/sources.list.d/pgdg.list ]; then
  log "adding apt.postgresql.org repo for Postgres 16"
  apt-get install -y curl ca-certificates gnupg lsb-release
  install -d /usr/share/keyrings
  curl -fsSL https://www.postgresql.org/media/keys/ACCC4CF8.asc \
    | gpg --dearmor -o /usr/share/keyrings/postgresql-archive-keyring.gpg
  echo "deb [signed-by=/usr/share/keyrings/postgresql-archive-keyring.gpg] https://apt.postgresql.org/pub/repos/apt ${VERSION_CODENAME}-pgdg main" \
    > /etc/apt/sources.list.d/pgdg.list
  apt-get update -y
fi

# Caddy stable from cloudsmith (Ubuntu universe has very old Caddy v2.4).
if [ ! -f /etc/apt/sources.list.d/caddy-stable.list ]; then
  log "adding caddy stable apt repo"
  apt-get install -y debian-keyring debian-archive-keyring apt-transport-https curl
  curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/gpg.key' \
    | gpg --dearmor -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg
  echo "deb [signed-by=/usr/share/keyrings/caddy-stable-archive-keyring.gpg] https://dl.cloudsmith.io/public/caddy/stable/deb/debian any-version main" \
    > /etc/apt/sources.list.d/caddy-stable.list
  apt-get update -y
fi

apt-get install -y --no-install-recommends \
  python3.11 python3.11-venv python3.11-dev \
  postgresql-16 postgresql-16-pgvector \
  caddy rsync \
  git curl jq ca-certificates gettext-base build-essential libpq-dev

log "apt install done"

# ---------------------------------------------------------------------------
# 4. Service user + directories
# ---------------------------------------------------------------------------

note "4. user + directories"

if ! id "$SERVICE_USER" >/dev/null 2>&1; then
  useradd --system --home-dir "$INSTALL_DIR" --shell /usr/sbin/nologin "$SERVICE_USER"
  log "created system user $SERVICE_USER"
else
  log "user $SERVICE_USER already exists"
fi

mkdir -p \
  "$INSTALL_DIR" \
  "$INSTALL_DIR/services" \
  "$INSTALL_DIR/vault" \
  "$INSTALL_DIR/migrations" \
  "$INSTALL_DIR/secrets" \
  "$INSTALL_DIR/.cache" \
  "$ETC_DIR" \
  "$LOG_DIR" \
  "$STATE_DIR" \
  "$STATE_DIR/fastembed" \
  "$STATE_DIR/huggingface"

# A vault elsewhere (VAULT_ROOT in .env) is created once; an existing folder
# keeps its owner.
if [ ! -d "$VAULT_ROOT" ]; then
  mkdir -p "$VAULT_ROOT"
  chown "$SERVICE_USER":"$SERVICE_USER" "$VAULT_ROOT"
fi

chmod 700 "$INSTALL_DIR/secrets" "$ETC_DIR"

# ---------------------------------------------------------------------------
# 5. Sync repo into install dir
# ---------------------------------------------------------------------------

note "5. sync repo → $INSTALL_DIR"

# Exclude development artifacts, and the data a running server keeps inside
# INSTALL_DIR: --delete must not reach it. -ef follows symlinks.
if [ "$REPO_ROOT" -ef "$INSTALL_DIR" ]; then
  log "the code is already in $INSTALL_DIR, not copying"
else
  # Notes and state may live under INSTALL_DIR with any name, and --delete must
  # not reach them: nothing at its top level that the checkout lacks is deleted,
  # and the configured folders are left alone wherever they are.
  keep=(--filter 'protect /*')
  # A folder name as an rsync pattern that matches this name only. rsync takes a
  # backslash as an escape in a pattern with *, ? or [, and literally otherwise.
  rsync_literal() {
    local name="$1"
    case "$name" in
      *[*?[]*)
        name="${name//\\/\\\\}"
        name="${name//\*/\\*}"
        name="${name//\?/\\?}"
        name="${name//\[/\\[}"
        ;;
    esac
    printf '%s' "$name"
  }
  for data in "${VAULT_ROOT:-}" "${STATE_DIR:-}" "${LOG_DIR:-}"; do
    [ -n "$data" ] || continue
    # Both ways: as written, and where a symlink leads.
    for resolve in -ms -m; do
      inside="$(realpath "$resolve" --relative-to="$INSTALL_DIR" "$data")"
      case "$inside" in
        .) die "$data is the install folder itself. Set VAULT_ROOT in $INSTALL_DIR/.env to a folder inside or outside it, then run this again" ;;
        ..|../*) ;;
        *) keep+=(--exclude "/$(rsync_literal "$inside")/") ;;
      esac
    done
  done
  rsync -a \
    --delete \
    "${keep[@]}" \
    --exclude '.git' \
    --exclude '.venv' \
    --exclude '__pycache__' \
    --exclude '*.pyc' \
    --exclude '.env' \
    --exclude 'secrets/' \
    --exclude '/.sanitize-private' \
    --exclude '/vault/' \
    "$REPO_ROOT/" "$INSTALL_DIR/"
fi

chown -R "$SERVICE_USER":"$SERVICE_USER" "$INSTALL_DIR" "$LOG_DIR" "$STATE_DIR"

# Search and the tool list work without writing, so the final check would not see
# this: a vault made by hand or on a mounted disk usually belongs to root.
sudo -u "$SERVICE_USER" test -w "$VAULT_ROOT" \
  || die "the vault $VAULT_ROOT is not writable by $SERVICE_USER, no note could be saved. Run: sudo chown -R $SERVICE_USER:$SERVICE_USER $VAULT_ROOT — then: sudo bash $REPO_ROOT/scripts/install.sh"

# ---------------------------------------------------------------------------
# 6. Python venv + deps
# ---------------------------------------------------------------------------

note "6. python venv"

if [ ! -x "$INSTALL_DIR/.venv/bin/python" ]; then
  sudo -u "$SERVICE_USER" python3.11 -m venv "$INSTALL_DIR/.venv"
  log "venv created"
else
  log "venv already exists"
fi

if [ -f "$INSTALL_DIR/requirements.txt" ]; then
  sudo -u "$SERVICE_USER" "$INSTALL_DIR/.venv/bin/pip" install --upgrade pip
  sudo -u "$SERVICE_USER" "$INSTALL_DIR/.venv/bin/pip" install -r "$INSTALL_DIR/requirements.txt"
  log "pip install done"
else
  log "WARNING: $INSTALL_DIR/requirements.txt missing — skipping pip install"
fi

# ---------------------------------------------------------------------------
# 7. Postgres database + pgvector + password
# ---------------------------------------------------------------------------

note "7. postgres"

systemctl enable --now postgresql

# Create role if absent (idempotent)
if ! sudo -u postgres psql -tAc "SELECT 1 FROM pg_roles WHERE rolname='$PG_USER';" | grep -q 1; then
  sudo -u postgres createuser "$PG_USER"
  log "created postgres role $PG_USER"
else
  log "role $PG_USER exists"
fi

# Generate a password on first install; step 2 brings the saved one on re-runs.
if [ -z "$PG_PASSWORD" ]; then
  PG_PASSWORD="$(openssl rand -hex 32)"
  log "generated new PG_PASSWORD (will be written to $ETC_DIR/secrets.env)"
fi

# Always (re)apply the password to the postgres role to keep them in sync.
# On stdin (printf is a shell builtin): arguments are visible to every user.
printf "ALTER USER %s WITH PASSWORD '%s';\n" "$PG_USER" "$PG_PASSWORD" \
  | sudo -u postgres psql -v ON_ERROR_STOP=1 >/dev/null
log "postgres role $PG_USER password set"

# Create DB if absent (idempotent)
if ! sudo -u postgres psql -tAc "SELECT 1 FROM pg_database WHERE datname='$PG_DATABASE';" | grep -q 1; then
  sudo -u postgres createdb -O "$PG_USER" "$PG_DATABASE"
  log "created database $PG_DATABASE"
else
  log "database $PG_DATABASE exists"
fi

sudo -u postgres psql -d "$PG_DATABASE" -c "CREATE EXTENSION IF NOT EXISTS vector;" >/dev/null
log "pgvector extension ready"

# ---------------------------------------------------------------------------
# 8. Write secrets.env BEFORE running migrations / issuing tokens
# ---------------------------------------------------------------------------

note "8. secrets.env"

# Single canonical EnvironmentFile consumed by all systemd units.
# Names MUST match what services/shared/config.py and the worker scripts read.
# Saved values are never changed: a repeat run only adds the keys it lacks.
SECRETS_ENV="$ETC_DIR/secrets.env"

# MCP_HOST: the servers listen on loopback only (Caddy fronts them).
# FASTMCP_STATELESS_HTTP: the inbox hook and the CLI clients send a single
# tools/call without an initialize handshake; FastMCP accepts that only so.
save_env "$SECRETS_ENV" "$SERVICE_USER" \
  "PG_HOST=$PG_HOST" "PG_PORT=$PG_PORT" "PG_DATABASE=$PG_DATABASE" \
  "PG_USER=$PG_USER" "PG_PASSWORD=$PG_PASSWORD" "VAULT_ROOT=$VAULT_ROOT" \
  "LOG_DIR=$LOG_DIR" "STATE_DIR=$STATE_DIR" \
  "FASTEMBED_CACHE_DIR=$STATE_DIR/fastembed" \
  "MCP_HOST=127.0.0.1" "FASTMCP_STATELESS_HTTP=1"
log "saved $SECRETS_ENV (review and add provider API keys as needed)"

# Also write a private install-time .env so the issue-token script and other
# manual CLI tools can read PG_PASSWORD without sudo. Same rule: only add.
INSTALL_ENV="$INSTALL_DIR/.env"
save_env "$INSTALL_ENV" "$SERVICE_USER" \
  "PG_HOST=$PG_HOST" "PG_PORT=$PG_PORT" "PG_DATABASE=$PG_DATABASE" \
  "PG_USER=$PG_USER" "PG_PASSWORD=$PG_PASSWORD" "VAULT_ROOT=$VAULT_ROOT" \
  "MCP_MEMORY_PORT=$MCP_MEMORY_PORT" "MCP_RECALL_PORT=$MCP_RECALL_PORT" \
  "MCP_SWARM_PORT=$MCP_SWARM_PORT" "DOMAIN${DOMAIN_CHANGED:+:}=$DOMAIN" "ACME_EMAIL=$ACME_EMAIL"

# ---------------------------------------------------------------------------
# 9. Run migrations
# ---------------------------------------------------------------------------

note "9. migrations"

if [ -d "$INSTALL_DIR/migrations" ] && [ -f "$INSTALL_DIR/scripts/migrate.sh" ]; then
  PG_DATABASE="$PG_DATABASE" bash "$INSTALL_DIR/scripts/migrate.sh"
else
  log "WARNING: migrations dir or migrate.sh missing — skipping"
fi

# ---------------------------------------------------------------------------
# 10. Generate admin agent token
# ---------------------------------------------------------------------------

note "10. admin token"

ADMIN_TOKEN_FILE="$INSTALL_DIR/secrets/admin.token"

if [ ! -s "$ADMIN_TOKEN_FILE" ]; then
  if [ -x "$INSTALL_DIR/.venv/bin/python" ] && [ -f "$INSTALL_DIR/scripts/issue-agent-token.py" ]; then
    # The redirect runs in this (root) shell; that's intentional since the
    # secrets dir is root-owned at this point. We chown to SERVICE_USER below.
    ( umask 077; : > "$ADMIN_TOKEN_FILE" )
    chmod 600 "$ADMIN_TOKEN_FILE"
    # shellcheck disable=SC2024
    PG_HOST="$PG_HOST" PG_PORT="$PG_PORT" \
    PG_DATABASE="$PG_DATABASE" PG_USER="$PG_USER" PG_PASSWORD="$PG_PASSWORD" \
      sudo -E -u "$SERVICE_USER" "$INSTALL_DIR/.venv/bin/python" \
      "$INSTALL_DIR/scripts/issue-agent-token.py" \
      --agent admin --scopes '*' --read-scopes '*,swarm-all' \
      > "$ADMIN_TOKEN_FILE"
    chmod 600 "$ADMIN_TOKEN_FILE"
    chown "$SERVICE_USER":"$SERVICE_USER" "$ADMIN_TOKEN_FILE"
    if [ ! -s "$ADMIN_TOKEN_FILE" ]; then
      die "admin token generation produced an empty file ($ADMIN_TOKEN_FILE) — check above for errors"
    fi
    log "admin token written to $ADMIN_TOKEN_FILE"
  else
    die "cannot issue admin token (venv or script missing)"
  fi
else
  log "admin token already exists at $ADMIN_TOKEN_FILE"
fi

# ---------------------------------------------------------------------------
# 11. Pre-download FastEmbed model (avoids first-request OOM under hardening)
# ---------------------------------------------------------------------------

note "11. FastEmbed model pre-download"

# The model the services will ask for.
saved_model="$(saved_env "$ETC_DIR/secrets.env" FASTEMBED_MODEL)"
FASTEMBED_MODEL="${saved_model:-${FASTEMBED_MODEL:-intfloat/multilingual-e5-large}}"
log "downloading $FASTEMBED_MODEL (about 2 GB, only the first time)"

# HOME, HF_HOME and the cache path are the ones the recall and ingest units set,
# so the services find what is downloaded here. The last line uses the model.
if ! (
  cd "$STATE_DIR" &&
  sudo -u "$SERVICE_USER" env \
    HOME="$STATE_DIR" \
    HF_HOME="$STATE_DIR/huggingface" \
    FASTEMBED_CACHE_PATH="$STATE_DIR/fastembed" \
    "$INSTALL_DIR/.venv/bin/python" -c '
import sys
from fastembed import TextEmbedding
next(iter(TextEmbedding(sys.argv[1]).embed(["check"])))
print("fastembed model ready")' "$FASTEMBED_MODEL"
); then
  die "NOT installed: the search model $FASTEMBED_MODEL could not be downloaded or loaded (the reason is above).
Check the internet connection and free disk space (df -h $STATE_DIR), then run again:
  sudo bash $REPO_ROOT/scripts/install.sh
Your notes and settings are kept."
fi

# ---------------------------------------------------------------------------
# 12. Render + install systemd units
# ---------------------------------------------------------------------------

note "12. systemd units"

INSTALLED_UNITS=()
for tpl in "$INSTALL_DIR"/systemd/*.service.template; do
  [ -f "$tpl" ] || continue
  base="$(basename "$tpl" .service.template)"
  out="/etc/systemd/system/gbrain-${base}.service"
  sed \
    -e "s|{{INSTALL_DIR}}|$INSTALL_DIR|g" \
    -e "s|{{SERVICE_USER}}|$SERVICE_USER|g" \
    -e "s|{{ETC_DIR}}|$ETC_DIR|g" \
    -e "s|{{LOG_DIR}}|$LOG_DIR|g" \
    -e "s|{{STATE_DIR}}|$STATE_DIR|g" \
    -e "s|{{VAULT_ROOT}}|$VAULT_ROOT|g" \
    "$tpl" > "$out"
  log "installed $out"
  INSTALLED_UNITS+=("gbrain-${base}")
done

systemctl daemon-reload

# ---------------------------------------------------------------------------
# 13. Caddy: public TLS with a domain, a loopback-only gateway without one
# ---------------------------------------------------------------------------

note "13. caddy"

GATEWAY_FILE=/etc/caddy/Caddyfile.d/gbrain.caddy
RENDERED=""
mkdir -p /etc/caddy/Caddyfile.d

if [ -n "$DOMAIN" ] && [ -n "$ACME_EMAIL" ]; then
  DOMAIN="$DOMAIN" ACME_EMAIL="$ACME_EMAIL" \
    envsubst < "$INSTALL_DIR/caddy/Caddyfile.template" > "$GATEWAY_FILE"
  RENDERED=yes
elif [ -n "$DOMAIN$ACME_EMAIL" ]; then
  log "WARNING: set both DOMAIN and ACME_EMAIL in .env — Caddy left unchanged"
elif [ -f "$GATEWAY_FILE" ] && ! grep -q 'bind 127.0.0.1' "$GATEWAY_FILE"; then
  log "no DOMAIN in .env: keeping the domain gateway from an earlier install"
else
  # Same routes, served on loopback only and without TLS.
  # shellcheck disable=SC2016
  sed -e 's|^${DOMAIN} {$|:8765 {|' -e 's|tls ${ACME_EMAIL}|bind 127.0.0.1|' \
    "$INSTALL_DIR/caddy/Caddyfile.template" > "$GATEWAY_FILE"
  RENDERED=yes
  # The package's own Caddyfile serves a welcome page on port 80 to everyone.
  # Only that untouched file is replaced: one with anything else in it stays.
  if [ -f /etc/caddy/Caddyfile ] && [ "$(sed -e 's/#.*//' -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//' \
      -e '/^$/d' -e '/^import Caddyfile\.d\/\*\.caddy$/d' /etc/caddy/Caddyfile | tr '\n' ' ')" \
      = ':80 { root * /usr/share/caddy file_server } ' ]; then
    # A name nothing has yet, so no earlier copy is ever overwritten.
    original=/etc/caddy/Caddyfile.dist
    number=0
    while [ -e "$original" ] || [ -L "$original" ]; do
      number=$((number + 1))
      original="/etc/caddy/Caddyfile.dist.$number"
    done
    cp -p /etc/caddy/Caddyfile "$original" \
      || die "could not copy /etc/caddy/Caddyfile to $original (the reason is above), so it was left unchanged.
Fix it, then run again: sudo bash $REPO_ROOT/scripts/install.sh"
    echo 'import Caddyfile.d/*.caddy' > /etc/caddy/Caddyfile
    log "removed the Caddy welcome page on port 80 (the original: $original)"
  fi
  log "no DOMAIN: local gateway on http://127.0.0.1:8765"
  log "from your computer: ssh -N -L 8765:127.0.0.1:8765 <user>@<server>"
fi

if [ -n "$RENDERED" ]; then
  log "rendered $GATEWAY_FILE"

  # Ensure main Caddyfile imports the .d directory
  if [ -f /etc/caddy/Caddyfile ] && ! grep -q 'Caddyfile.d/' /etc/caddy/Caddyfile; then
    echo 'import Caddyfile.d/*.caddy' >> /etc/caddy/Caddyfile
    log "added 'import Caddyfile.d/*.caddy' to /etc/caddy/Caddyfile"
  fi

  if systemctl reload caddy || systemctl restart caddy; then
    log "caddy reloaded"
  elif [ -n "$DOMAIN" ]; then
    die "caddy did not start: journalctl -u caddy -n 50"
  else
    log "WARNING: the local gateway did not start: journalctl -u caddy -n 50"
  fi
fi

systemctl enable --now caddy || log "WARNING: caddy did not start: journalctl -u caddy -n 50"

# ---------------------------------------------------------------------------
# 14. Start services (memory-mcp, recall-mcp, swarm-mcp, swarm-worker, ingest-worker)
# ---------------------------------------------------------------------------

note "14. start services"

SERVICES=(
  gbrain-memory-mcp
  gbrain-recall-mcp
  gbrain-swarm-mcp
  gbrain-swarm-worker
  gbrain-ingest-worker
)
systemctl enable "${SERVICES[@]}"
# A repeat run: forget earlier crashes and restart, so that new code and new
# unit files are what runs. Step 15 reports what did not come up.
systemctl reset-failed "${SERVICES[@]}" 2>/dev/null || true
systemctl restart "${SERVICES[@]}" || log "WARNING: a service did not start"

# ---------------------------------------------------------------------------
# 15. Check that the services and the gateway answer
# ---------------------------------------------------------------------------

note "15. smoke test"

GBRAIN_START_TIMEOUT="${GBRAIN_START_TIMEOUT:-300}"
GBRAIN_CHECK_INTERVAL="${GBRAIN_CHECK_INTERVAL:-10}"
SMOKE="$INSTALL_DIR/scripts/smoke-test.sh"

# fail WHAT LOOK-AT
fail() {
  die "NOT installed: $1
Look at the reason: $2
Fix it, then run again: sudo bash $REPO_ROOT/scripts/install.sh
Your notes and settings are kept."
}

# The gateway as this server can reach it: the loopback one, or the domain on
# the local Caddy (with its real certificate, whatever DNS says from here).
gateway_base="" gateway_resolve=""
if [ -f "$GATEWAY_FILE" ]; then
  if grep -q 'bind 127.0.0.1' "$GATEWAY_FILE"; then
    gateway_base="http://127.0.0.1:8765"
  else
    site="$(sed -n 's/^\([^[:space:]#{]\{1,\}\) {$/\1/p' "$GATEWAY_FILE" | head -n 1)"
    if [ -n "$site" ]; then
      gateway_base="https://$site" gateway_resolve="$site:443:127.0.0.1"
    fi
  fi
fi
[ -n "$gateway_base" ] || fail "no gateway was set up: set both DOMAIN and ACME_EMAIL in $INSTALL_DIR/.env, or neither" \
  "sudo grep -E '^[[:space:]]*(export[[:space:]]+)?(DOMAIN|ACME_EMAIL)=' $INSTALL_DIR/.env"

# smoke BASE RESOLVE: ask the three services, directly when BASE is empty.
smoke() {
  INSTALL_DIR="$INSTALL_DIR" MCP_BASE="$1" MCP_RESOLVE="$2" \
    MCP_MEMORY_PORT="$MCP_MEMORY_PORT" MCP_RECALL_PORT="$MCP_RECALL_PORT" \
    MCP_SWARM_PORT="$MCP_SWARM_PORT" bash "$SMOKE" 2>&1
}

restart_counts() {
  local service
  for service in "${SERVICES[@]}"; do
    systemctl show -p NRestarts --value "$service"
  done | tr '\n' ' '
}

# Sets problem and look_at; both stay empty when everything works.
check_install() {
  local service before="$restarts" output
  problem="" look_at=""
  restarts="$(restart_counts)"
  for service in "${SERVICES[@]}"; do
    if ! systemctl is-active --quiet "$service"; then
      problem="$service is not active"
      look_at="journalctl -u $service -n 50 --no-pager"
      return 0
    fi
  done
  if [ "$restarts" != "$before" ]; then
    problem="a service keeps restarting (restart counts: $restarts)"
    look_at="systemctl status 'gbrain-*'; journalctl -u 'gbrain-*' -n 50 --no-pager"
    return 0
  fi
  if ! output="$(smoke "" "")"; then
    problem="the services do not answer:
$output"
    look_at="journalctl -u 'gbrain-*' -n 50 --no-pager
If the reason is http=401, the admin token no longer works: sudo rm $INSTALL_DIR/secrets/admin.token"
    return 0
  fi
  if ! output="$(smoke "$gateway_base" "$gateway_resolve")"; then
    problem="the gateway $gateway_base does not answer:
$output"
    look_at="journalctl -u caddy -n 50 --no-pager"
    if [ -n "$gateway_resolve" ]; then
      look_at="$look_at
With a domain: its DNS A record must point to this server, ports 80 and 443 must be open"
    fi
  fi
}

[ -f "$SMOKE" ] || fail "$SMOKE is missing: copy the whole repository" "ls $INSTALL_DIR/scripts"

log "waiting for the services (loading the model can take a few minutes)"
restarts="$(restart_counts)"
deadline=$((SECONDS + GBRAIN_START_TIMEOUT))
while :; do
  sleep "$GBRAIN_CHECK_INTERVAL"
  check_install
  [ -n "$problem" ] || break
  [ "$SECONDS" -lt "$deadline" ] || fail "$problem" "$look_at"
  log "not ready yet: ${problem%%$'\n'*}"
done
log "smoke test passed: the services and $gateway_base answer"

# ---------------------------------------------------------------------------
# 16. Done
# ---------------------------------------------------------------------------

note "16. done"

cat <<EOF

gbrain install complete.

EOF

log "admin token written to $ADMIN_TOKEN_FILE. Read: sudo cat $ADMIN_TOKEN_FILE"

cat <<EOF

Next steps:
  1. Verify services are listening:  ss -tlnp | grep -E '876[5-9]'
  2. Issue per-agent tokens:         $INSTALL_DIR/.venv/bin/python $INSTALL_DIR/scripts/issue-agent-token.py --agent <name> --scopes '20-daily,30-decisions,50-external,50-knowledge,70-runbooks,80-error-patterns,90-inbox'
     Scopes are vault folders. Recall only: --scopes '' --read-scopes '*'
  3. Point your local agents at:     https://<domain>/{memory,recall,swarm}/mcp
     Without a domain:               http://127.0.0.1:8765/{memory,recall,swarm}/mcp
     (from another computer keep open: ssh -N -L 8765:127.0.0.1:8765 <user>@<server>)
  4. Set up the inbox-agent:         bash scripts/install-local.sh
     (on your own computer, in your copy of this repository)
  5. Review $ETC_DIR/secrets.env and add provider API keys you want available.

Version: ${new_version:-unknown} (cat $INSTALL_DIR/VERSION)
Logs:    journalctl -u gbrain-memory-mcp -f
Vault:   $VAULT_ROOT
Secrets: $INSTALL_DIR/secrets/ (mode 0600)

EOF
