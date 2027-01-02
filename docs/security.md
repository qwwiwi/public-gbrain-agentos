# Security

What this system protects, what it does not, and how to keep an unintentional mistake from becoming a breach.

---

## Threat model

**What is protected:**

- Every request to an MCP service needs a valid credential: `Authorization: Bearer <token>`, or a Hermes signature ([clients.md](clients.md)). Without one the service answers 401 before anything else happens, so the list of tools and the server name and version are not shown either. A tool call that writes to a folder outside the token's scopes is refused, and so is one that changes messages between agents or reads tasks without that right.
- One address is public on purpose: `/` of the Caddy gateway answers the words `gbrain MCP gateway`, for a browser check or an uptime monitor. It shows no version, no paths and nothing about your notes.
- Caddy + Let's Encrypt provides TLS for all public-facing traffic. Bearer tokens never traverse plain HTTP in normal operation.
- Postgres is reachable only on localhost (`pg_hba.conf` default in Ubuntu's `postgresql-16` package). Services authenticate to it with a password.
- The notes belong to the `gbrain` system user, and the services may write only to the vault, their logs and their state folder. The installer does not hide the vault from other users of the same server: if there are any, run `sudo chmod 750 /opt/gbrain/vault`.

**What is NOT protected:**

- **The admin agent token has full power.** It reads every note, writes into any folder, changes tasks and sends messages. (New tokens are issued by a script with access to the database, not with this token.) Treat it like a root SSH key.
- **The Postgres password has full power.** Anyone with Postgres-superuser-equivalent access can `DROP TABLE`, alter the schema, or read tokens (the sha256 column does not protect against a chosen-prefix attack if the password is leaked).
- **A compromised local workstation owns its agent tokens.** The inbox-agent token lives in `${INBOX_AGENT_HOME}/.claude/.mcp.json` — if your laptop is stolen and unlocked, the attacker can write into `50-external` and `90-inbox`.
- **The brain VPS is a single point of failure.** No HA, no read replicas, no geo-redundancy. If the VPS is compromised, the attacker has everything.
- **The vault contains whatever you put into it.** If you forward private messages to the bot, those messages are in `vault/50-external/` in plain text. Anyone with read access to the vault filesystem can read them. Encrypt the volume if the threat model demands it.

---

## Token issuance and rotation

**Issue:**

```bash
sudo -u gbrain /opt/gbrain/.venv/bin/python /opt/gbrain/scripts/issue-agent-token.py \
  --agent <name> \
  --scopes '30-decisions,90-inbox'
```

Prints the raw token once to stdout. Store it in a password manager. Never paste it into a chat, never commit it, never echo it back to logs.

The scopes argument restricts which vault folders the agent can write into. A `recall-only` agent gets no write folders but still needs read scopes (`--scopes '' --read-scopes '*'`). A scoped writer gets only the folders it needs:

| Agent role | Suggested scopes |
|---|---|
| Coordinator (full agent) | `20-daily, 30-decisions, 50-external, 50-knowledge, 70-runbooks, 80-error-patterns, 90-inbox` |
| Inbox-agent (Telegram bot) | `30-decisions, 50-external, 50-knowledge, 90-inbox` |
| Coder agent (writes runbooks, error-patterns) | `30-decisions, 70-runbooks, 80-error-patterns, 90-inbox` |
| Reviewer agent | `30-decisions, 80-error-patterns, 90-inbox` |
| Read-only research agent | (empty write scopes, `--read-scopes '*'`) |

If you leave `--read-scopes` out, the agent reads the same folders it writes. If you pass it empty (`--read-scopes ''`), the agent cannot read notes at all.

**What a recall-only token (`--scopes '' --read-scopes '*'`) can do:**

- search and read all notes; it cannot create or change any;
- it cannot send, acknowledge or escalate messages between agents, and cannot read tasks, task history or agent statuses, unless you give it that right by name (below);
- with `GBRAIN_TOOLS=all` it can also look at the messages it sent or received itself (`stats`, `get_delivery`, `list_recent_deliveries`, `list_my_pending`) and list its own slots (changing them needs `slots`). Messages between other agents stay hidden unless it has the right `swarm-all` (below).

### Messages between agents and the task board

| Right | Tools | Who has it |
|---|---|---|
| Change deliveries | `notify`, `ack`, `broadcast`, `escalate` | `swarm` in the write scopes, or a working agent |
| See the messages of **all** agents | `stats`, `get_delivery`, `list_recent_deliveries` | `swarm-all` in the read scopes, always by name: `*` does not include it. The installer gives it to the admin token |
| Read the task board | `task_get`, `task_list`, `task_history`, `agent_status`, `agent_list` | `10-tasks` in the read scopes, or a working agent |

A **working agent** is one whose write scopes hold a vault folder, `10-tasks` or `*`. So tokens issued before this rule to agents that write keep working unchanged. A `*` in the **read** scopes is about notes and grants none of these rights. Changing tasks still needs `10-tasks` in the write scopes ([task-mcp-integration.md](task-mcp-integration.md)).

To give a recall-only agent one of these rights without replacing its token, run on the server (leave out the line you do not need):

```bash
sudo -u gbrain psql -d gbrain -c "UPDATE agent_tokens SET can_write_scopes = array_append(can_write_scopes, 'swarm') WHERE agent='<name>' AND NOT ('swarm' = ANY(can_write_scopes));"
sudo -u gbrain psql -d gbrain -c "UPDATE agent_tokens SET can_read_scopes = array_append(can_read_scopes, '10-tasks') WHERE agent='<name>' AND NOT ('10-tasks' = ANY(can_read_scopes));"
```

The change applies from the next request. For a new token, name the rights when you issue it: `--scopes 'swarm' --read-scopes '*,10-tasks'`.

An agent that only receives messages still gets them without any right: the worker marks a delivery as done when the receiver accepts it. It needs `swarm` to call `ack` itself, or to work through `list_my_pending`.

`ack` closes only a delivery addressed to the caller. For someone else's it changes nothing and answers `acked: false`, whatever rights the token has.

`swarm-all` is for you, the owner: a dashboard of the whole queue, for example. The `admin` token has it: a new install issues the token with it, and an upgrade to 0.2.0 adds it to the `admin` token you already have. Without it the three tools in that row work for every agent, but show only what the agent itself sent or received. To give it to an existing token:

```bash
sudo -u gbrain psql -d gbrain -c "UPDATE agent_tokens SET can_read_scopes = array_append(can_read_scopes, 'swarm-all') WHERE agent='<name>' AND NOT ('swarm-all' = ANY(can_read_scopes));"
```

**Keys inside messages.** When the worker turns a message into text for the recipient, it hides what looks like a key or a password (`[hidden: looks like a credential]`), in fields and inside the text. This is a safety net, not a way to send keys: a password made of ordinary words is not recognised, and the original message stays in the database as it was sent.

A folder name is not enough for the task board: `60-tasks` is a folder for notes, `10-tasks` is the right to the board.

**Revoke:**

```bash
sudo -u gbrain /opt/gbrain/.venv/bin/python /opt/gbrain/scripts/issue-agent-token.py --agent <name> --revoke
```

Sets `revoked_at = now()`. The next auth check excludes the row.

**Rotate** (give the same agent a new token):

Each agent has exactly one token. When you issue a new one, the old one stops working at once, so the agent is cut off until it gets the new token. Do **not** run `--revoke` afterwards: it would cancel the token you have just issued.

1. Note the agent's current folders, because issuing replaces them too: `sudo -u gbrain psql -d gbrain -c "SELECT can_write_scopes, can_read_scopes FROM agent_tokens WHERE agent='<name>';"`
2. Pick a quiet moment and issue the new token with the same folders: `sudo -u gbrain /opt/gbrain/.venv/bin/python /opt/gbrain/scripts/issue-agent-token.py --agent <name> --scopes '...' --read-scopes '...'`
3. Put the new token into the agent's `.mcp.json`.
4. Restart the agent and check that it can reach the brain.

The `admin` token is also saved in `/opt/gbrain/secrets/admin.token`, and the installer uses that file for its final check. To rotate it, run `sudo rm /opt/gbrain/secrets/admin.token` and then the installer again: it issues a new one and saves it there.

---

## AuthCaptureMiddleware — why it matters

Earlier MCP server versions read the `Authorization` header inside the tool handler via `ctx.request_context.request.headers`. Under FastMCP's `streamable-http` transport with `FASTMCP_STATELESS_HTTP=1`, that mapping is empty by the time the tool handler runs — the HTTP layer has already discarded request context.

The fallback path in those versions was an `MCP-FALLBACK-TOKEN` env variable. If no header arrived, the call was attributed to a single fallback agent. Result: every other agent looked like the fallback agent in the audit log, in the `agent` column of `documents`, in the `from_agent` column of `delivery_outbox`. Six agents could all be writing, but `audit_log` would show them all as one.

This distribution ships with `AuthCaptureMiddleware` in the `server.py` of all four services (memory, recall, swarm, task). The middleware:

1. Runs at the ASGI layer (before FastMCP's HTTP app).
2. Reads `Authorization` from `scope['headers']`.
3. Stores it in a module-level `_REQUEST_AUTH: ContextVar[str | None]`.
4. Calls the inner app.

Tool handlers' `_extract_token()` reads the ContextVar. If empty, they raise `PermissionError` → 401. **No silent fallback. No env fallback.** If your stack is missing the middleware, your audit trail is unreliable. Upgrade before exposing the brain to multiple agents.

To verify the middleware is in place:

```bash
grep -l 'AuthCaptureMiddleware' services/*/server.py
# Should list: memory_mcp, recall_mcp, swarm_mcp, task_mcp

grep -rl 'MCP-FALLBACK-TOKEN\|FALLBACK-AGENT' services/
# Should be empty.
```

---

## Network exposure

There are two supported topologies. Pick one.

### Option A: public domain with Caddy + TLS

```
internet ---> :443 Caddy ---> :8767/8/6 (localhost) MCP services
```

- UFW rules: `ufw allow 80/tcp` (ACME challenge), `ufw allow 443/tcp`, `ufw default deny incoming`.
- MCP services bind `127.0.0.1` only (`MCP_HOST=127.0.0.1`).
- Postgres binds `127.0.0.1` only (default).
- SSH on 22 is the only other open port. Restrict to your IP or a jumphost if possible.

This is the recommended default. TLS + Bearer is layered defense — neither alone is sufficient; both together raise the cost of attack significantly.

### Option B: no domain, SSH tunnel, no public exposure

```
your computer ---> ssh tunnel ---> 127.0.0.1:8765 Caddy ---> :8767/8/6 (localhost) MCP services
```

- Leave `DOMAIN` empty: `install.sh` binds the gateway to `127.0.0.1` only.
- No port 80/443 exposed publicly; SSH is the only way in. The installer removes the welcome page the Caddy package serves on port 80; a `/etc/caddy/Caddyfile` you have edited is left as it is, with whatever it publishes.
- On your computer: `ssh -N -L 8765:127.0.0.1:8765 <user>@<server>` (the server address may be its Tailscale one).
- Bearer auth still required — SSH access and MCP auth layer.

This is appropriate when (a) you do not have a domain or do not want public TLS, and (b) every machine that runs an agent can open an SSH connection to the server.

### What NOT to do

- **Do NOT bind MCP services to `0.0.0.0` without a firewall.** Even with Bearer auth, exposing 8767/8/6 to the internet means anyone can hammer the auth endpoint indefinitely. UFW + firewall rules are not optional.
- **Do NOT put the brain behind Cloudflare proxied DNS** for the MCP endpoints. Cloudflare's proxy buffers SSE / streaming, breaking the `streamable-http` transport. Use DNS-only (`proxied=false`) for MCP subdomains.
- **Do NOT expose Postgres on the public network.** Even with a password, this is a `DROP TABLE` risk if the password leaks. Postgres → localhost only.

---

## Vault privacy

The vault is plain markdown on disk owned by the `gbrain` system user. Anyone who can read the filesystem as that user (or root) can read every note.

**Implications:**

- **Backups must be encrypted.** If you `rsync` the vault to a remote backup target, use `restic` (built-in encryption) or `borg`, not plain `rsync`. The vault contains potentially private content the bot has captured.
- **Do not commit the vault to a public git remote.** The `vault-template/` folder in this repo is the starter skeleton (READMEs, templates, no actual content). The live vault at `${VAULT_ROOT}` is a separate thing and must not be pushed. Ensure your `.gitignore` excludes it.
- **Encrypt the volume** if the VPS provider's snapshot system is part of your threat model. Hetzner/DO/Linode snapshots are stored unencrypted by default. LUKS at the partition level mitigates this.

---

## Telegram and BotFather

The bot token from BotFather is a shared secret. Anyone with the token can impersonate the bot:

- Read incoming messages directed at the bot (in chats where it's added).
- Send messages as the bot.

**Treat the bot token like a password:**

- Stored in `${INBOX_AGENT_HOME}/secrets/telegram-bot-token`, mode 600.
- Never logged. The compile and digest scripts do not echo it.
- Never committed.

Your numeric Telegram id is not secret — anyone who has ever DM'd a public bot has exposed theirs. It is the allowlist: `PRINCE_CHAT_ID` in `${INBOX_AGENT_HOME}/.env` is the one person whose messages the bot processes. Do not set it to `0`: that lets anyone who knows the bot's name put messages into your vault.

If you suspect the bot token leaked:

1. Revoke it: `/revoke` in `@BotFather`, then `/newbot` or `/token` for a new one.
2. Write the new token into `${INBOX_AGENT_HOME}/secrets/telegram-bot-token`.
3. Restart the bot (whatever process / launchd / systemd unit you use).

---

## Audit log

Every MCP write logs a row in `audit_log` with `agent`, `tool`, `args_summary`, `result_status`, `latency_ms`. This is your forensic trail. Inspect it:

```sql
SELECT ts, agent, tool, result_status
FROM audit_log
WHERE ts > now() - interval '24 hours'
ORDER BY ts DESC
LIMIT 50;
```

If you see writes from an agent you do not expect, investigate immediately — either rotate the token or revoke it.

Refused writes to a folder are not in the table; they are in the log of the service: `journalctl -u gbrain-memory-mcp | grep 'cannot write'`.

Recall calls are NOT in `audit_log` by default (read-only, high volume). If you need read auditing, modify `services/recall_mcp/` to write a separate `recall_log` table.

---

## Updating after a security advisory

If a CVE lands in one of the dependencies (FastMCP, uvicorn, asyncpg, FastEmbed, pgvector, Caddy, Postgres):

1. Read the advisory. Determine which service is affected.
2. Pin the patched version in `requirements.txt`.
3. Rebuild the venv on the VPS: `sudo -u gbrain /opt/gbrain/.venv/bin/pip install -r /opt/gbrain/requirements.txt --upgrade`.
4. Restart the affected service: `sudo systemctl restart gbrain-<service>-mcp`.
5. Verify health: `journalctl -u gbrain-<service>-mcp -n 50 --no-pager`.

Do not skip this. Long-running services that are publicly reachable accumulate exposure.
