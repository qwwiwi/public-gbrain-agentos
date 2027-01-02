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
  printf 'db=%q db_kb=%q owner=%q connection=(-h %q -p %q)\n' \
    "$database" "$database_kb" "$owner" "$pg_host" "$pg_port"
  printf 'backups=%q\n' "$backups"
  printf 'database_acl=%q\n' "$database_acl"
  printf 'items=('
  printf ' %q' "${paths[@]%/}"
  printf ' )\n'
  cat <<'RESTORE'
# How it works: everything is unpacked and checked next to the working files and
# the working database. Then the services stop, the files change places by
# renames, and the last step renames the databases in one transaction. Until
# that step is done the old state can be put back; after it the new one is
# complete. The journal tells the next run what an interrupted one has moved and
# which temporary database it has made. No other database is ever dropped.

copy="$(cd "$(dirname "$0")" && pwd)"
cd /
umask 077
trap '' PIPE # a closed terminal must not stop it halfway
journal="$backups/restore.unfinished"
stamp="$(date -u +%Y%m%d_%H%M%S)"
# "new" is the temporary database: empty, or a name this tool has made up.
# "step": preparing (nothing is moved), swapping, undone (everything is back).
new="" old="" from="$copy" new_role="" step="" checked=""
# Item number i: targets[i] goes to kept[i], staged[i] comes in its place.
targets=() staged=() kept=()
stages=() keeps=() units=()

say() { printf '%s\n' "$*" || true; }
as_postgres() { local tool="$1"; shift; sudo -u postgres "$tool" "${connection[@]}" "$@"; }
exists() { [ -e "$1" ] || [ -L "$1" ]; }
# rename(2) itself: mv would copy to another disk, or move into a folder.
move() { LC_ALL=C perl -e 'rename($ARGV[0], $ARGV[1]) or die "$ARGV[0]: $!\n"' -- "$1" "$2"; }

# count CATALOG COLUMN NAME: 1 or 0; nothing when PostgreSQL does not answer.
count() {
  printf "SELECT count(*) FROM %s WHERE %s = :'name';\n" "$1" "$2" \
    | as_postgres psql -X -d postgres -qtA -v ON_ERROR_STOP=1 -v name="$3" || true
}

save_journal() {
  declare -p step new old from targets staged kept stages keeps units > "$journal.new" \
    && mv -f -- "$journal.new" "$journal" && sync -f -- "$backups"
}

# Files back to their places. Safe to repeat: a staged copy that is not in its
# folder is in use, and a kept one is missing from its place.
put_back() {
  local i target stage keep ok=yes
  for i in "${!targets[@]}"; do
    target="${targets[i]}" stage="${staged[i]}" keep="${kept[i]}"
    if [ -n "$stage" ] && ! exists "$stage" && exists "$target"; then
      move "$target" "$stage" || { ok=""; continue; }
    fi
    exists "$keep" || continue
    if exists "$target"; then # somebody made a new one in the meantime
      move "$target" "$keep.newer" || { ok=""; continue; }
      echo "Kept aside: $keep.newer" >&2
    fi
    move "$keep" "$target" || ok=""
  done
  [ -n "$ok" ]
}

# The files are back: written down before anything of that run is removed.
rolled_back() {
  step=undone targets=() staged=() kept=()
  # If the disk is too full to write it, no journal says the same.
  save_journal || rm -f -- "$journal" "$journal.new"
}

drop_temporary() { [ -z "$new" ] || as_postgres dropdb --if-exists "$new"; }

# What a run that changed nothing leaves behind.
clean_up() {
  rm -rf -- "${stages[@]}"
  local folder
  for folder in "${keeps[@]}"; do
    [ ! -d "$folder" ] || find "$folder" -depth -type d -empty -delete
  done
}

stuck() {
  trap - EXIT
  echo "[restore ERROR] $1 The restore is NOT finished, the services are stopped. Both versions are on the disk." >&2
  echo "Fix the reason above and run the same command again, it puts everything back first: sudo bash $copy/restore.sh" >&2
  exit 1
}

undo() {
  trap - EXIT
  trap '' HUP INT TERM
  set +e
  local result="Nothing was changed"
  if [ "${#targets[@]}" -gt 0 ]; then
    result="Everything was put back"
    put_back || stuck "$1 The files could not be put back."
  fi
  [ ! -f "$journal" ] || rolled_back || stuck "$1"
  if [ "${#units[@]}" -gt 0 ] && ! systemctl start "${units[@]}"; then
    echo "The services did not start: systemctl status 'gbrain-*'" >&2
  fi
  # The journal goes last, and stays while the temporary database does: one of
  # an earlier run is not dropped before this copy is checked.
  local gone=yes
  if [ -n "$new" ]; then
    { [ -n "$checked" ] && drop_temporary; } || gone=""
  fi
  [ -z "$new_role" ] || as_postgres dropuser --if-exists "$owner"
  clean_up
  [ -z "$gone" ] || rm -f -- "$journal" "$journal.new"
  echo "[restore ERROR] $1 $result: the database and the files are as they were." >&2
  exit 1
}

finish() {
  trap - EXIT
  rm -rf -- "${stages[@]}" || true
  say "Restored: the database $db, the notes, the settings and the keys."
  [ -z "$old" ] || say "The database as it was before is kept under the name $old."
  local folder
  for folder in "${keeps[@]}"; do
    if [ -n "$(find "$folder" ! -type d -print -quit)" ]; then
      say "The files as they were before, with the notes made after the copy, are kept in $folder"
    else # there was nothing before: a new server
      find "$folder" -depth -type d -empty -delete || true
    fi
  done
  say "The services are stopped. Run the installer again: it starts and checks them."
  rm -f -- "$journal"
  exit 0
}

[ "$(id -u)" -eq 0 ] || { echo "Run it with sudo." >&2; exit 1; }
mkdir -p -- "$backups"
exec 9< "$backups"
flock -n 9 || { echo "[restore ERROR] Another restore is running. Wait until it ends." >&2; exit 1; }
say "If this is cut off before a line that begins with \"Restored\" or an error, run the same command again:"
say "  sudo bash $copy/restore.sh"

if [ -f "$journal" ]; then
  # shellcheck disable=SC1090
  . "$journal"
  case "$step" in
    preparing|undone) ;; # nothing is moved
    *)
      case "$(count pg_database datname "$new")" in
        0) # The last step was done, only the report is missing.
          [ "$from" != "$copy" ] || finish
          rm -rf -- "${stages[@]}"
          new="" stages=() keeps=()
          ;;
        1)
          say "The previous restore was interrupted. Putting everything back first ..."
          put_back || stuck "The files could not be put back."
          rolled_back || stuck "Could not write $journal."
          ;;
        *) stuck "PostgreSQL does not answer (sudo systemctl start postgresql)." ;;
      esac
      ;;
  esac
  # The services it stopped stay in "units" and in the journal until they run.
fi
trap 'undo "It was stopped."' EXIT
trap 'exit 1' HUP INT TERM

gzip -t "$copy/files.tar.gz" || undo "files.tar.gz is damaged."
checked=yes
# What an interrupted run left: its temporary database and unpacked files.
drop_temporary || undo "The temporary database $new could not be removed (the reason is above)."
clean_up
new="" old="" from="$copy" targets=() staged=() kept=() stages=() keeps=()

# One staging folder on every disk, so that a rename is enough later.
declare -A stage_on=() base_of=() members_of=() need_on=() path_on=()
for item in "${items[@]}"; do
  target="/$item" base="$(dirname "/$item")"
  # A mounted disk cannot be renamed itself, its contents can.
  ! mountpoint -q -- "$target" || base="$target"
  (umask 022 && mkdir -p -- "$base") || undo "Could not create $base."
  disk="$(stat -c %d -- "$base") $(findmnt -nro TARGET -T "$base" || true)"
  [ -n "${stage_on[$disk]:-}" ] || stage_on[$disk]="$base"
  base_of[$item]="${stage_on[$disk]}"
  members_of[${stage_on[$disk]}]+="$item"$'\n'
done

# need FOLDER KB: what will be written there, added up for every disk.
need() {
  local disk
  disk="$(stat -c %d -- "$1")"
  path_on[$disk]="$1"
  need_on[$disk]=$((${need_on[$disk]:-0} + $2))
}
for base in "${!members_of[@]}"; do
  mapfile -t members <<< "${members_of[$base]%$'\n'}"
  kb="$(tar -tvzf "$copy/files.tar.gz" -- "${members[@]}" \
    | awk '{ kb += int(($3 + 4095) / 4096) * 4 + 4 } END { print kb + 0 }')" \
    || undo "files.tar.gz could not be read."
  need "$base" "$kb"
done
data="$(as_postgres psql -X -d postgres -qtA -c 'SHOW data_directory')" \
  || undo "PostgreSQL does not answer (the reason: sudo systemctl status postgresql)."
# While loading, PostgreSQL also writes its log: as much again, up to 1 GB.
need "$data" $((db_kb + (db_kb < 1048576 ? db_kb : 1048576)))
for disk in "${!need_on[@]}"; do
  free="$(df -k --output=avail -- "${path_on[$disk]}" | tail -n 1)"
  [ "$free" -ge "${need_on[$disk]}" ] \
    || undo "Not enough free space for ${path_on[$disk]}: $((need_on[$disk] / 1024 + 1)) MB needed, $((free / 1024)) MB free."
done

say "Unpacking and checking the files ..."
for base in "${!members_of[@]}"; do
  stage="$base/.gbrain_restoring" keep="$base/.gbrain_before_$stamp"
  mapfile -t members <<< "${members_of[$base]%$'\n'}"
  ! exists "$keep" || undo "$keep exists already. Try again."
  rm -rf -- "$stage"
  stages+=("$stage") keeps+=("$keep")
  mkdir -- "$stage" || undo "Could not create $stage."
  tar -xzpf "$copy/files.tar.gz" -C "$stage" -- "${members[@]}" \
    || undo "The files could not be unpacked (the reason is above)."
  # Compared with the copy byte by byte, with owners and modes.
  tar -dzf "$copy/files.tar.gz" -C "$stage" -- "${members[@]}" >&2 \
    || undo "The unpacked files differ from the copy (see above)."
done

say "Restoring the database $db ..."
case "$(count pg_roles rolname "$owner")" in
  1) ;;
  0) # a new server; the installer gives it the password
    new_role=yes
    as_postgres createuser "$owner" || undo "Could not create the database user $owner."
    ;;
  *) undo "PostgreSQL does not answer." ;;
esac
# A name of this run only, written down before the database exists.
new="gbrain_restoring_$(tr -d - < /proc/sys/kernel/random/uuid)" step=preparing
save_journal || { new=""; undo "Could not write $journal."; }
as_postgres createdb -O "$owner" "$new" || undo "Could not create a database."
# The rights on the database itself, before anything is in it. pg_restore does
# not bring them to a database with another name. A role that is not here is
# skipped.
if [ -n "$database_acl" ]; then
  as_postgres psql -X -d postgres -q --single-transaction -v ON_ERROR_STOP=1 \
    -v new="$new" -v acl="$database_acl" > /dev/null <<'SQL' || undo "The rights on the database could not be restored."
SELECT format('REVOKE ALL ON DATABASE %I FROM PUBLIC', :'new') \gexec
SELECT format('GRANT %s ON DATABASE %I TO %s %s', p, :'new', coalesce(quote_ident(r), 'PUBLIC'),
              CASE WHEN g THEN 'WITH GRANT OPTION' END)
  FROM json_to_recordset(:'acl') AS a(p text, r text, g boolean)
 WHERE r IS NULL OR r IN (SELECT rolname FROM pg_roles) \gexec
SQL
fi
as_postgres pg_restore --exit-on-error -d "$new" < "$copy/database.dump" \
  || undo "The copy of the database could not be read."
case "$(count pg_database datname "$db")" in
  1) old="${db}_before_$stamp" ;;
  0) ;;
  *) undo "PostgreSQL does not answer." ;;
esac
sync -f -- "${stages[@]}" || undo "The files could not be written to the disk."

mapfile -t active < <(systemctl list-units --plain --no-legend --state=active 'gbrain-*' | awk '{print $1}')
for unit in "${active[@]}"; do
  case " ${units[*]} " in *" $unit "*) ;; *) units+=("$unit") ;; esac
done
step=swapping
save_journal || undo "Could not write $journal."
[ "${#units[@]}" -eq 0 ] || systemctl stop "${units[@]}" || undo "The services could not be stopped."

plan() { targets+=("$1") staged+=("$2") kept+=("$3"); }
plan_all() {
  local item base target stage keep path name
  shopt -s dotglob nullglob
  for item in "${items[@]}"; do
    base="${base_of[$item]}" target="/$item"
    stage="$base/.gbrain_restoring/$item" keep="$base/.gbrain_before_$stamp/$item"
    (umask 022 && mkdir -p -- "$(dirname "$target")") && mkdir -p -- "$(dirname "$keep")" || return 1
    if ! mountpoint -q -- "$target"; then
      plan "$target" "$stage" "$keep"
      continue
    fi
    mkdir -p -- "$keep" || return 1
    for path in "$stage"/*; do
      name="${path##*/}"
      case "$name" in lost+found|.gbrain_before_*|.gbrain_restoring) continue ;; esac
      plan "$target/$name" "$path" "$keep/$name"
    done
    for path in "$target"/*; do
      name="${path##*/}"
      case "$name" in lost+found|.gbrain_before_*|.gbrain_restoring) continue ;; esac
      exists "$stage/$name" || plan "$path" "" "$keep/$name"
    done
  done
}
plan_all || { targets=(); undo "Could not prepare the folders for the previous files."; }
save_journal || { targets=(); undo "Could not write $journal."; }

# From here to the end nothing may interrupt it: a lost connection, Ctrl+C.
trap '' HUP INT TERM
for i in "${!targets[@]}"; do
  ! exists "${targets[i]}" || move "${targets[i]}" "${kept[i]}" \
    || undo "${targets[i]} could not be replaced (the reason is above)."
  [ -z "${staged[i]}" ] || move "${staged[i]}" "${targets[i]}" \
    || undo "${targets[i]} could not be replaced (the reason is above)."
done
sync -f -- "${keeps[@]}" || undo "The files could not be written to the disk."

# The last step. The old database may be missing: a new server.
as_postgres psql -X -d postgres -q --single-transaction -v ON_ERROR_STOP=1 \
  -v db="$db" -v new="$new" -v old="$old" <<'SQL' || true
SELECT format('ALTER DATABASE %I RENAME TO %I', :'db', :'old') WHERE :'old' <> '' \gexec
ALTER DATABASE :"new" RENAME TO :"db";
SQL
# Asked, not assumed: the connection can break after the work is done.
case "$(count pg_database datname "$new")" in
  0) finish ;;
  1) undo "The database could not be replaced (the reason is above; does something else still use it?)." ;;
  *) stuck "PostgreSQL does not answer (sudo systemctl start postgresql)." ;;
esac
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

  backups="$(realpath -m -- "${BACKUP_DIR:-/var/backups/gbrain}")"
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

  # How much space restore.sh has to find.
  database_kb="$(sudo -u postgres psql -X -h "$pg_host" -p "$pg_port" -d "$database" -qtA \
    -c 'SELECT pg_database_size(current_database()) / 1024')" \
    || die "the size of the database $database is unknown (the reason is above)"

  # Empty: the rights are the default ones.
  database_acl="$(sudo -u postgres psql -X -h "$pg_host" -p "$pg_port" -d "$database" -qtA -c "
    SELECT (SELECT coalesce(json_agg(json_build_object(
              'p', a.privilege_type, 'r', r.rolname, 'g', a.is_grantable)), '[]')
              FROM aclexplode(d.datacl) a LEFT JOIN pg_roles r ON r.oid = a.grantee)
      FROM pg_database d WHERE d.datname = current_database() AND d.datacl IS NOT NULL")" \
    || die "the rights on the database $database are unknown (the reason is above)"

  echo "Copying the notes from $vault and the settings ..."
  local path
  paths=("${vault#/}/")
  for path in "$settings" "$install_dir/secrets" "$install_dir/VERSION" "$etc_dir" /etc/caddy; do
    case "$path" in "$vault"/*) continue ;; esac # it is in the copy already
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
