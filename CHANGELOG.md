# Changelog

What changed in each version. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), the numbers follow [Semantic Versioning](https://semver.org/). While the number starts with 0, a new version may need an action from you: it is described here. How to upgrade: [docs/upgrading.md](docs/upgrading.md).

## [Unreleased]

## [0.2.0] - 2027-01-02

The first numbered release. Installs made before it have no `/opt/gbrain/VERSION` file.

### Added

- The file `VERSION` holds the version number. The installer shows the version it installs and the one it found, and `cat /opt/gbrain/VERSION` shows it on the server.
- [docs/upgrading.md](docs/upgrading.md): how to upgrade, also from an install without a version. [docs/RELEASING.md](docs/RELEASING.md): how a release is made. A release badge in the README.
- The installer waits while a new server is still installing its own updates, instead of failing with "Unable to acquire the dpkg frontend lock".

- `scripts/backup.sh` copies the database, the notes, the settings and the keys of a server of any version, checks the copy and puts a `restore.sh` into it. `restore.sh` unpacks and checks everything first, then swaps the database and the files together: when something fails, both are put back as they were. The replaced database and files are kept. It also works on a new server that has no such database yet. If it is cut off in the middle (a power failure), run it again: it puts everything back first.

### Changed

- **Recall-only tokens need two rights by name.** This is about a token whose write scopes hold no vault folder, no `10-tasks` and no `*`:
  - `notify`, `ack`, `broadcast`, `escalate` need `swarm` in the write scopes;
  - `task_get`, `task_list`, `task_history`, `agent_status`, `agent_list` need `10-tasks` in the read scopes. A `*` read scope does not grant it.

  Tokens of agents that write (the coordinator, inbox, coder, reviewer and admin tokens of the guides) work as before. To add a right to an existing token, without replacing it:

  ```bash
  sudo -u gbrain psql -d gbrain -c "UPDATE agent_tokens SET can_write_scopes = array_append(can_write_scopes, 'swarm') WHERE agent='<name>' AND NOT ('swarm' = ANY(can_write_scopes));"
  sudo -u gbrain psql -d gbrain -c "UPDATE agent_tokens SET can_read_scopes = array_append(can_read_scopes, '10-tasks') WHERE agent='<name>' AND NOT ('10-tasks' = ANY(can_read_scopes));"
  ```

  See [docs/security.md](docs/security.md#messages-between-agents-and-the-task-board).
- **`ack` closes only messages addressed to the caller.** For somebody else's message it answers `acked: false` and changes nothing.
- **An agent sees only its own messages in the queue.** `stats`, `get_delivery` and `list_recent_deliveries` (shown with `GBRAIN_TOOLS=all`) cover what the caller sent or received. To see the messages of all agents a token needs `swarm-all` in the read scopes; `*` does not include it. The installer gives it to the `admin` token, on an upgrade too (migration `007_admin_queue_right.sql`). For any other token:

  ```bash
  sudo -u gbrain psql -d gbrain -c "UPDATE agent_tokens SET can_read_scopes = array_append(can_read_scopes, 'swarm-all') WHERE agent='<name>' AND NOT ('swarm-all' = ANY(can_read_scopes));"
  ```
- **A `task_id` belongs to one message.** `notify` with the id of a message that has another sender, recipient or payload is refused with an explanation. Before, it answered with success and the second message was lost. Sending the same message again is still safe.
- `DOMAIN` is the full host name (`mcp.example.com`), not the bare domain. The installer recognises the old value and keeps the address your agents use.
- The Stop hook of the agent template writes the log of whole events (`logs/verbose-*.jsonl`) only with `STOP_HOOK_VERBOSE=1`. It needs the file `redact.py` next to it; `agent-template/install.sh` puts it there.
- A `task_id` you give to `notify` may have at most 128 characters.
- When a token may not write to the task board, the error names the missing right (`10-tasks`) and says that `60-tasks`, a notes folder, does not give it.

### Fixed

- The server self-check (`sudo -u gbrain /opt/gbrain/.venv/bin/python /opt/gbrain/scripts/gbrain_doctor.py`) no longer reports faults on a healthy server: it uses the services' settings and user, and it now sees a stuck search-index queue.
- The installer works from start to end on a clean server, and a repeated run keeps the values in `.env` and `secrets.env`.
- The search model is stored in the state folder of the services, not in the temporary folder.
- One broken job no longer stops the indexing of all other notes.
- `scripts/install-vps.sh` installs `rsync` on a server that has none, such as a minimal Ubuntu.
- A wrong address in `AGENT_GATEWAYS` no longer stops the delivery to other agents, nor sends their messages twice.
- The commands that the agent installer prints, and the hooks it sets up, work in a home folder with spaces in its name.
- One message that cannot be turned into text no longer stops the delivery of all others: it is marked as failed.
- The agent template: the Stop hook saves the beginning of the answer instead of an empty mark, and the installer prints a launch command that exists.
- An upgrade no longer deletes notes in a vault under the install folder whose name contains `[`, and `*` or `?` in a folder name no longer protects look-alike folders from the upgrade.
- The installer hint about a missing gateway shows the `DOMAIN` and `ACME_EMAIL` lines instead of the whole `.env`, which holds the database password.
- Without a domain the installer removes the Caddy welcome page on port 80 (an edited `Caddyfile` is left as it is).
- `scripts/install-local.sh` fills your Telegram id into the crontab example; the old `<YOUR_TG_USER_ID>` form was read by the shell as a redirection.
- The telegram-chip tests are skipped, not failed, when telethon is not installed.
- README and guides checked against the code: commands, paths, rights, requirements, links.

### Security

- `recall` no longer follows a link into a folder that the token may not read or that the search did not ask for.
- The swarm worker hides what looks like a key or a password when it turns a message into a prompt: in fields at any depth and inside the text. Its log no longer quotes the answers of gateways.
- The Stop hook hides keys and passwords before it saves the beginning of an answer: that text is sent as a search query at the next start.
- The guides run the smoke test as the service user, not as root.
- `.env` and `secrets.env` are replaced by rename from a mode 0600 sibling file instead of being edited in place.
- `.sanitize-private` is no longer copied to the server. A server that already has it keeps it: `sudo rm -f /opt/gbrain/.sanitize-private`.

[Unreleased]: https://github.com/qwwiwi/public-gbrain-agentos/compare/v0.2.0...HEAD
[0.2.0]: https://github.com/qwwiwi/public-gbrain-agentos/releases/tag/v0.2.0
