# Changelog

## Unreleased

### Changed: what a recall-only or read-only token may do

A token whose write scopes hold no vault folder, no `10-tasks` and no `*` now needs the right by name:

- `notify`, `ack`, `broadcast`, `escalate` need `swarm` in the write scopes;
- `task_get`, `task_list`, `task_history`, `agent_status`, `agent_list` need `10-tasks` in the read scopes. A `*` read scope does not grant it.

Tokens of agents that write (the coordinator, inbox, coder, reviewer and admin tokens of the guides) work as before, with no change on the server. Recall-only tokens lose sending and acknowledging messages and reading the task board.

To add a right to an existing token, without replacing it:

```bash
sudo -u gbrain psql -d gbrain -c "UPDATE agent_tokens SET can_write_scopes = array_append(can_write_scopes, 'swarm') WHERE agent='<name>' AND NOT ('swarm' = ANY(can_write_scopes));"
sudo -u gbrain psql -d gbrain -c "UPDATE agent_tokens SET can_read_scopes = array_append(can_read_scopes, '10-tasks') WHERE agent='<name>' AND NOT ('10-tasks' = ANY(can_read_scopes));"
```

See [docs/security.md](docs/security.md#messages-between-agents-and-the-task-board).

### Fixed

- An upgrade no longer deletes notes in a vault under the install folder whose name contains `[`, and `*` or `?` in a folder name no longer protects look-alike folders from the upgrade.
- `.env` and `secrets.env` are replaced by rename from a mode 0600 sibling file instead of being edited in place.
- `.sanitize-private` is no longer copied to the server. A server that already has it keeps it: `sudo rm -f /opt/gbrain/.sanitize-private`.
- The installer hint about a missing gateway shows the `DOMAIN` and `ACME_EMAIL` lines instead of the whole `.env`, which holds the database password.
- Without a domain the installer removes the Caddy welcome page on port 80 (an edited `Caddyfile` is left as it is).
- `scripts/install-local.sh` fills your Telegram id into the crontab example; the old `<YOUR_TG_USER_ID>` form was read by the shell as a redirection.
- The telegram-chip tests are skipped, not failed, when telethon is not installed.
- Guides: install `rsync` on the server before the first copy, the recall-only token command, the gateway check, `python3-venv`, Ubuntu 22.04 and 24.04, five services, measured memory use.
