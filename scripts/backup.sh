#!/usr/bin/env bash
# backup.sh — a checked copy of everything a gbrain server keeps: the database,
# the notes, the settings and the keys.
#
# Run it from your computer, in the project folder. Works for an install of any
# version, nothing has to be on the server beforehand:
#   ssh root@<VPS_IP> 'sudo bash -s' < scripts/backup.sh
#
# The copy is a folder in /var/backups/gbrain on the server (BACKUP_DIR), only
# root can open it. restore.sh inside puts everything back. If anything goes
# wrong, the script stops with an error and leaves no copy at all.

set -euo pipefail

# The saved files are read, never executed: their owner is the service user and
# this script runs as root. Both functions are the same as in install.sh.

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

# setting KEY DEFAULT: what the services use; secrets.env wins, as in install.sh.
setting() {
  local value
  value="$(saved_env "$secrets" "$1")"
  [ -n "$value" ] || value="$(dotenv_value "$settings" "$1")"
  printf '%s' "${value:-$2}"
}

die() { printf '[backup ERROR] %s\n' "$*" >&2; exit 1; }

# However the script ends before the copy is complete, it says so.
finish() {
  [ -z "$complete" ] || return 0
  if [ -n "$work" ] && [ -d "$work" ]; then
    rm -f -- "$work/database.dump" "$work/files.tar.gz" "$work/restore.sh" "$work/list"
    rmdir -- "$work"
  fi
  echo "NO COPY WAS MADE. Do not upgrade until this works." >&2
}

# What restore.sh does, with the names of this server in front.
write_restore() {
  printf '#!/usr/bin/env bash\n'
  printf '# Puts this copy back. On the server: sudo bash %q\n' "$copy/restore.sh"
  printf 'set -euo pipefail\n'
  printf 'db=%q owner=%q connection=(-h %q -p %q)\n' "$database" "$owner" "$pg_host" "$pg_port"
  cat <<'RESTORE'
copy="$(cd "$(dirname "$0")" && pwd)"
cd /
new="${db}_restoring" old="${db}_before_$(date -u +%Y%m%d_%H%M%S)" units=()
as_postgres() { local tool="$1"; shift; sudo -u postgres "$tool" "${connection[@]}" "$@"; }

undo() {
  as_postgres dropdb --if-exists "$new" || true
  [ "${#units[@]}" -eq 0 ] || systemctl start "${units[@]}" || true
  echo "[restore ERROR] $1 Nothing was changed: the database and the files are as they were." >&2
  exit 1
}

[ "$(id -u)" -eq 0 ] || { echo "Run it with sudo." >&2; exit 1; }
gzip -t "$copy/files.tar.gz" || undo "files.tar.gz is damaged."

# The copy goes into a new database first. The working one is not touched yet.
echo "Restoring the database $db ..."
as_postgres createdb -O "$owner" "$new" || undo "Could not create a database."
as_postgres pg_restore --exit-on-error -d "$new" < "$copy/database.dump" \
  || undo "The copy of the database could not be read."

mapfile -t units < <(systemctl list-units --plain --no-legend --state=active 'gbrain-*' | awk '{print $1}')
[ "${#units[@]}" -eq 0 ] || systemctl stop "${units[@]}"
as_postgres psql -d postgres -q --single-transaction -v ON_ERROR_STOP=1 \
  -v db="$db" -v new="$new" -v old="$old" <<'SQL' || undo "Something else still uses the database."
ALTER DATABASE :"db" RENAME TO :"old";
ALTER DATABASE :"new" RENAME TO :"db";
SQL

tar -xzpf "$copy/files.tar.gz" -C / || {
  echo "[restore ERROR] The database is restored, some of the files are not (the reason is above)." >&2
  echo "Fix it and repeat: sudo tar -xzpf '$copy/files.tar.gz' -C /" >&2
  exit 1
}
echo "Restored: the database $db, the notes, the settings and the keys."
echo "The database as it was before is kept under the name $old."
echo "The services are stopped. Run the installer again: it starts and checks them."
RESTORE
}

main() {
  umask 077
  cd / # the postgres user may not enter the current folder
  work="" complete=""
  trap finish EXIT
  [ "$(id -u)" -eq 0 ] || die "it has to run as root: ssh <user>@<server> 'sudo bash -s' < scripts/backup.sh"

  local install_dir="${INSTALL_DIR:-/opt/gbrain}" etc_dir="${ETC_DIR:-/etc/gbrain}"
  secrets="$etc_dir/secrets.env" settings="$install_dir/.env"
  [ -f "$secrets" ] || [ -f "$settings" ] \
    || die "no settings of gbrain here (neither $secrets nor $settings). Is this the right server?"

  database="$(setting PG_DATABASE gbrain)"
  owner="$(setting PG_USER gbrain)"
  pg_host="$(setting PG_HOST /var/run/postgresql)"
  pg_port="$(setting PG_PORT 5432)"
  case "$pg_host" in
    /*) ;;
    # The postgres user enters through the socket without a password.
    localhost|127.0.0.1|::1) pg_host=/var/run/postgresql ;;
    *) die "the database is on another server ($pg_host). Make its copy there" ;;
  esac
  local vault
  vault="$(realpath -m -- "$(setting VAULT_ROOT "$install_dir/vault")")" # where a link leads
  [ -d "$vault" ] || die "the folder with the notes does not exist: $vault"

  local backups="${BACKUP_DIR:-/var/backups/gbrain}"
  copy="$backups/$(date -u +%Y-%m-%d-%H%M%S)"
  mkdir -p -- "$backups"
  # A folder without ".unfinished" in its name is always a complete copy.
  work="$copy.unfinished"
  mkdir -- "$work"

  echo "Copying the database $database ..."
  # The custom format can be checked without restoring it. Through a pipe: given
  # a file, pg_dump leaves an unused tail in it, twice the size, and a damaged
  # end would go unnoticed.
  sudo -u postgres pg_dump -Fc -h "$pg_host" -p "$pg_port" -d "$database" | cat > "$work/database.dump" \
    || die "the database $database could not be copied (the reason is above)"
  pg_restore --list "$work/database.dump" > "$work/list" && pg_restore -f /dev/null "$work/database.dump" \
    || die "the copy of the database $database is damaged. Check the free space: df -h $backups"
  local table
  for table in documents agent_tokens delivery_outbox; do
    grep -q " TABLE DATA public $table " "$work/list" \
      || die "there is no table $table in the database $database. Is it the right one?"
  done

  echo "Copying the notes from $vault and the settings ..."
  local path paths=("${vault#/}/")
  for path in "$settings" "$install_dir/secrets" "$install_dir/VERSION" "$etc_dir" /etc/caddy; do
    [ ! -e "$path" ] || paths+=("${path#/}")
  done
  tar -C / -czf "$work/files.tar.gz" -- "${paths[@]}" \
    || die "the files could not be copied (the reason is above). If a note changed at that moment, run this again"
  tar --quoting-style=literal -tzf "$work/files.tar.gz" > "$work/list" \
    && grep -qxF -- "${vault#/}/" "$work/list" \
    || die "the copy of the files is damaged. Check the free space: df -h $backups"
  local notes
  notes="$(grep -c '\.md$' "$work/list" || true)"

  write_restore > "$work/restore.sh"
  rm -f -- "$work/list"
  mv -- "$work" "$copy"
  complete=yes

  cat <<EOF

The copy is ready and checked: $copy
  database.dump   $(du -h "$copy/database.dump" | cut -f1)  the database $database
  files.tar.gz    $(du -h "$copy/files.tar.gz" | cut -f1)  $notes notes from $vault, settings, keys
  restore.sh      puts it back: sudo bash $copy/restore.sh

There are passwords and keys inside: do not send the copy to anybody.
EOF
}

# bash reads this script from stdin; the commands inside must not.
main "$@" < /dev/null
