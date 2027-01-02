# Setup — manual install

If you want to deploy this without handing `AGENT.md` to a Claude Code agent, follow these steps yourself. They mirror what the agent does, written for a human who already knows SSH and Postgres.

The steps assume:

- A fresh Ubuntu 22.04 or 24.04 LTS VPS (a rented server) with SSH access and sudo.
- A local Mac / Linux / WSL workstation with Python 3.11+, `crontab`, and the `claude` CLI installed. On Ubuntu and WSL `scripts/install-local.sh` also needs the venv package (`python3.12-venv` on Ubuntu 24.04): `sudo apt install python3-venv`.
- This repo cloned locally at `~/public-gbrain-agentos/` (or wherever).

Estimated time: 30–45 minutes including waiting for `apt`.

---

## Step 0: pre-flight on your local machine

```bash
cd ~/public-gbrain-agentos
bash scripts/sanitize-check.sh
```

If sanitize-check exits 0, the repo is clean. If not, re-clone and try again. Do not edit by hand to make it pass.

It looks for keys and tokens, private network addresses and home directory paths. The line `private list NOT checked` is normal for your own install: it concerns people who publish changes and keep a list of their own server names in `.sanitize-private`.

Confirm you can SSH to the VPS:

```bash
ssh <USER>@<VPS_IP> "uname -a && lsb_release -a"
```

You should see `Ubuntu 22.04` or `Ubuntu 24.04`. Anything else — stop: the installer refuses other systems.

---

## Step 1: push the repo to the VPS

`rsync` has to be on the server as well, and a clean Ubuntu image may not have it. Install it first (as `root`, leave out `sudo`):

```bash
ssh <USER>@<VPS_IP> "sudo apt-get update && sudo apt-get install -y rsync"
```

Then, from your local machine. Not `root`? Add `--rsync-path='sudo rsync'` after `-avz`: `/opt` belongs to `root`, and the line works when `sudo` on the server asks no password.

```bash
rsync -avz \
  --exclude '.git' \
  --exclude '.venv' \
  --exclude '__pycache__' \
  --exclude '/vault/' \
  --exclude '/secrets/' \
  --exclude '/.env' \
  --exclude '/.sanitize-private' \
  ~/public-gbrain-agentos/ <USER>@<VPS_IP>:/opt/gbrain/
```

Verify:

```bash
ssh <USER>@<VPS_IP> "ls /opt/gbrain/"
```

You should see `AGENT.md`, `README.md`, `services/`, `migrations/`, `scripts/`, etc.

---

## Step 2: run the installer

SSH to the VPS and run the install script:

```bash
ssh <USER>@<VPS_IP>
cd /opt/gbrain
sudo bash scripts/install.sh
```

Most of the time goes into downloads (the search model alone is about 2 GB). Running it again is safe, and it is how you finish an installation that stopped half-way. It will:

1. Install `python3.11`, `postgresql-16` with `pgvector`, and `caddy` (the web server in front of the services).
2. Create the system user `gbrain`, the database and its password.
3. Run the database migrations.
4. Create an empty vault at `/opt/gbrain/vault/`. Folders appear as notes are written; `vault-template/README.md` explains what each is for.
5. Create a Python virtualenv at `/opt/gbrain/.venv/` and install the requirements.
6. Write the first **admin token** to `/opt/gbrain/secrets/admin.token`. It is not printed; read it with `sudo cat /opt/gbrain/secrets/admin.token`.
7. Download the search model.
8. Install the systemd units (background services that start with the server) and configure Caddy.
9. Start five services: `gbrain-memory-mcp`, `gbrain-recall-mcp`, `gbrain-swarm-mcp`, `gbrain-swarm-worker`, `gbrain-ingest-worker`. On a repeat run they are restarted.
10. Check that all five stay up and answer, including one real search.

HTTPS on your own domain: put `DOMAIN=mcp.example.com` and `ACME_EMAIL=you@example.com` into `/opt/gbrain/.env` before running the installer (see Step 6). Without them the services answer on the server itself only.

The installation is complete only if the output ends with `gbrain install complete.` followed by `Next steps`. If it ends with `NOT installed:`, the message says what failed, which log to read and which command to run again.

---

## Step 3: verify services are healthy

The installer has checked this already. To look again later:

```bash
systemctl status gbrain-memory-mcp gbrain-recall-mcp gbrain-swarm-mcp gbrain-swarm-worker gbrain-ingest-worker --no-pager
```

All five must say `active (running)`. If any says `failed`:

```bash
journalctl -u <service-name> -n 100 --no-pager
```

The most common causes:

- **Postgres not ready when service started** — `systemctl restart <service>` once Postgres is up.
- **Port already in use** — another service grabbed 8765–8768. Find it: `ss -tlnp | grep 876`.
- **Permission denied on vault** — the `gbrain` user must own the vault: `sudo chown -R gbrain:gbrain /opt/gbrain/vault`.

---

## Step 4: run smoke test

The installer runs it as its last step. To run it again, on the VPS:

```bash
cd /opt/gbrain
sudo -u gbrain bash scripts/smoke-test.sh
```

`sudo -u gbrain` runs it as the service user, who may read the admin token. A pass ends with `all 3 services healthy` (memory, recall, swarm); for recall it also prints `recall search OK`.

A line with `http=401` means the token in `/opt/gbrain/secrets/admin.token` no longer works: remove that file and run the installer again. Any other `[smoke FAIL]` line names the service: read its log with `journalctl -u gbrain-<name>-mcp -n 100`.

---

## Step 5: issue agent tokens

Decide which agents will use the brain. At minimum:

- **coordinator-agent** — your main Claude Code agent. Full scope set.
- **inbox-agent** — the local Telegram bot. Restricted scopes.

On the VPS:

```bash
cd /opt/gbrain
sudo -u gbrain /opt/gbrain/.venv/bin/python scripts/issue-agent-token.py \
  --agent coordinator-agent \
  --scopes '20-daily,30-decisions,50-external,50-knowledge,70-runbooks,80-error-patterns,90-inbox'

sudo -u gbrain /opt/gbrain/.venv/bin/python scripts/issue-agent-token.py \
  --agent inbox-agent \
  --scopes '30-decisions,50-external,50-knowledge,90-inbox'
```

Each command prints the token once. Copy both to your password manager immediately.

To add more agents later (e.g. `coder-agent`, `reviewer-agent`, a research bot), re-run with the appropriate scopes.

---

## Step 6: TLS via Caddy (optional but recommended)

If you have a domain (e.g. `mcp.example.com`) with an A record pointing at `<VPS_IP>`, Caddy will issue a Let's Encrypt cert automatically. To add the domain after the first install, put `DOMAIN` and `ACME_EMAIL` into `/opt/gbrain/.env` and run the installer again.

`install.sh` writes this to `/etc/caddy/Caddyfile.d/gbrain.caddy`; with your domain it looks like this:

```
mcp.example.com {
    tls you@example.com

    handle_path /memory/* {
        reverse_proxy 127.0.0.1:8767 {
            flush_interval -1
            header_up Host {upstream_hostport}
        }
    }
    handle_path /recall/* {
        reverse_proxy 127.0.0.1:8768 {
            flush_interval -1
            header_up Host {upstream_hostport}
        }
    }
    handle_path /swarm/* {
        reverse_proxy 127.0.0.1:8766 {
            flush_interval -1
            header_up Host {upstream_hostport}
        }
    }
    handle_path /task/* {
        reverse_proxy 127.0.0.1:8769 {
            flush_interval -1
            header_up Host {upstream_hostport}
        }
    }
    handle {
        respond "gbrain MCP gateway" 200
    }

    log {
        output file /var/log/caddy/gbrain.access.log {
            roll_size 50mb
            roll_keep 7
        }
        format json
    }
}
```

`flush_interval -1` disables buffering — required for SSE / streamable-http transport.

Reload:

```bash
sudo systemctl reload caddy
journalctl -u caddy -n 50 --no-pager
```

You should see Caddy obtain a cert (look for `certificate obtained successfully`). If it fails:

- DNS A record propagated? `dig mcp.example.com`.
- Port 80 open? `sudo ufw status`. Caddy needs 80 for HTTP-01 ACME challenge, plus 443 for HTTPS.
- See `docs/troubleshooting.md` Q: "Caddy can't get TLS cert".

Test from outside:

```bash
curl -sS https://mcp.example.com/
```

Should print `gbrain MCP gateway`.

If you set up a domain earlier and later run the installer with `DOMAIN` empty, the domain stays as it is: the installer does not switch a working public address back to local-only.

**Without a domain** skip the DNS and certificate part: with `DOMAIN` empty, `install.sh` serves the same paths on `127.0.0.1:8765` of the server. On your computer keep this running while agents work:

```bash
ssh -N -L 8765:127.0.0.1:8765 <USER>@<VPS_IP>
```

and use `http://127.0.0.1:8765` wherever this guide says `https://mcp.example.com`.

---

## Step 7: install inbox-agent locally

On your local workstation (not the VPS):

```bash
cd ~/public-gbrain-agentos
bash scripts/install-local.sh
```

The script:

- creates `${INBOX_AGENT_HOME}` (default `~/.claude-lab/inbox-agent`)
- copies `inbox-agent/` skeleton in
- renders `.mcp.json` from `inbox-agent/config/.mcp.json.template`, substituting your VPS URL and the inbox-agent token
- saves your numeric Telegram id to `.env` and the bot token to `secrets/telegram-bot-token`, readable by you only (mode 600)
- creates the bot's Python environment in `${INBOX_AGENT_HOME}/.venv` and installs its packages

It does not check that the server answers. Check it yourself with the inbox-agent token:

```bash
read -r -s -p "Token: " TOKEN; echo
printf 'Authorization: Bearer %s\n' "$TOKEN" | curl -sS -o /dev/null -w '%{http_code}\n' \
  -H @- -H 'Content-Type: application/json' -H 'Accept: application/json, text/event-stream' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}' <BRAIN_URL>/recall/mcp
```

`<BRAIN_URL>` is `https://<DOMAIN>`, or `http://127.0.0.1:8765` without a domain (with the SSH tunnel open). `200` means the server is reachable and the token works, `401` – wrong token, no answer – firewall, DNS or tunnel.

---

## Step 8: create the Telegram bot

If you do not already have a bot:

1. Open Telegram, search for `@BotFather`.
2. `/newbot`.
3. Pick a display name (e.g. `My Inbox`).
4. Pick a username (must end in `bot`, e.g. `my_inbox_bot`).
5. Copy the token BotFather returns. Format: `123456:ABCdef...`.
6. `/setprivacy` → choose your bot → `Enable`. Privacy ON means the bot only sees DMs and replies — recommended.

The installer asks for the token. If you skipped it then, save it now (mode 600 from the start):

```bash
export INBOX_AGENT_HOME="$HOME/.claude-lab/inbox-agent"
read -r -s -p "Bot token: " BOT_TOKEN; echo
( umask 077; printf '%s\n' "$BOT_TOKEN" > "$INBOX_AGENT_HOME/secrets/telegram-bot-token" )
```

The bot answers only you. The installer asks for your numeric Telegram id (message `@userinfobot`, it replies with it) and saves it as `PRINCE_CHAT_ID` in `${INBOX_AGENT_HOME}/.env`. To change or add it later, edit that line, or run `bash scripts/install-local.sh` again.

`bot.py` reads `PRINCE_CHAT_ID` from that file — only messages from this user reach the hook, and without it the bot does not start.

Now start the bot daemon (step 7 installed its packages):

```bash
export INBOX_AGENT_HOME="$HOME/.claude-lab/inbox-agent"
nohup "$INBOX_AGENT_HOME/.venv/bin/python" "$INBOX_AGENT_HOME/bot.py" \
  >> "$INBOX_AGENT_HOME/logs/bot.log" 2>&1 &
```

For long-running setups, wire `bot.py` into systemd or launchd instead of `nohup`. Verify:

```bash
printf 'url = "https://api.telegram.org/bot%s/getMe"\n' "$(cat "$INBOX_AGENT_HOME/secrets/telegram-bot-token")" | curl -sS -K - | jq .
tail -20 "$INBOX_AGENT_HOME/logs/bot.log"
```

The first prints `ok: true` with the bot's username (the token is passed on stdin, so it does not show in the process list). `bot.log` shows `Application started`.

---

## Step 9: install crontab

`install-local.sh` (step 7) wrote your Telegram id into its copy of the crontab example and offered to install it. If `crontab -l` already shows `compile.sh` and `daily-digest.sh`, skip this step. If the `daily-digest.sh` line there has no number after `PRINCE_CHAT_ID=` (an older install), run `install-local.sh` again and answer `y`. Otherwise:

```bash
CRON="$HOME/.claude-lab/inbox-agent/scripts/crontab.example"
if grep -q 'YOUR_TG_USER_ID' "$CRON"; then
  echo "STOP: put your numeric Telegram id in place of the placeholder in $CRON"
else
  (crontab -l 2>/dev/null; cat "$CRON") | crontab -
fi
crontab -l
```

You should see two entries: `compile.sh` every 15 minutes and `daily-digest.sh` at 09:00 UTC.

The compile job turns new raw files into structured notes in `${INBOX_AGENT_HOME}/compiled/` on your computer. The digest job sends a recap of the last 26 hours to Telegram.

---

## Step 10: end-to-end smoke

On your phone or desktop Telegram:

1. Send `/start` to your bot. It should reply with a brief help message within 2 seconds.
2. Send a URL (YouTube, article, anything). It should ack within ~2 seconds: `Got it` (the exact text lives in `inbox-agent/bot.py`).
3. From your Claude Code agent (configured with the coordinator-agent token in `.claude/.mcp.json`), call:

   ```
   recall.recent(scope="50-external", limit=5)
   ```

4. The URL must appear with `agent: inbox-agent` and a recent `created_at`.

If yes — done. The brain is live.

If no — read `docs/troubleshooting.md` in this order: bot not responding → ingest worker not embedding → recall returns empty.

---

## Step 11 (Path B only): generate a personal agent workspace

This step is **optional**. Skip it if you only want the brain + inbox-agent (that is Path A — you are already done at step 10).

If you want one or more personal Claude Code agents that share this brain (a coordinator, a coder, a marketer, a researcher), use the `agent-template/` generator. Run it once per agent.

```bash
cd ~/public-gbrain-agentos
bash agent-template/install.sh
```

The script is interactive. Press Enter to take the default. It asks about:

- **Agent** – name, role, one-sentence description, character. The workspace folder (the *agent id*) is the name in lower case with hyphens: `Coder Agent` gives `coder-agent`, and that is the id to use when you issue the token. The script does not ask where to install.
- **Models** – primary (`opus`), research, number of subagents. They are written into `core/AGENTS.md` as information; the model is chosen when you start `claude`.
- **You** – name, form of address, time zone, languages, budget limit, GitHub name.
- **MCP host** — your brain URL. `https://mcp.example.com` with a domain, otherwise `http://127.0.0.1:8765` with the SSH tunnel from Step 6 open (the script renders all three paths).
- **agent bearer token** — leave blank for now. The script writes `CHANGE_ME` in its place, you replace it in step 13.
- **agent scopes** — the folders this agent will write to, the same list you give in step 12.
- **skills** — whether to link the skills of this repository into the workspace.

The script creates `~/.claude-lab/<agent-id>/.claude/` with the full skeleton: `CLAUDE.md`, `core/USER.md`, `core/rules.md`, `core/MEMORY.md`, `core/LEARNINGS.md`, `core/AGENTS.md`, `core/warm/decisions.md`, `core/hot/handoff.md`, `core/hot/recent.md`, `tools/TOOLS.md`, `settings.json`, plus `hooks/` (stop / session-start / pre-compact) and `scripts/` (memory rotation). All template files are rendered with your answers using a `sed_i` helper that works on both macOS and Linux.

Run it again for each additional agent you want.

Verify the skeleton:

```bash
WORKSPACE=~/.claude-lab/<agent-id>/.claude
ls -la "$WORKSPACE"
test -f "$WORKSPACE/CLAUDE.md"
test -f "$WORKSPACE/core/rules.md"
test -f "$WORKSPACE/.mcp.json"
test -x "$WORKSPACE/hooks/stop-hook.sh"
test -x "$WORKSPACE/scripts/trim-hot.sh"
```

All checks must pass. If any fails, read the install.sh output for which template did not render and re-run.

---

## Step 12 (Path B only): issue a per-agent Bearer token

For each personal agent, on the VPS:

```bash
sudo -u gbrain /opt/gbrain/.venv/bin/python /opt/gbrain/scripts/issue-agent-token.py \
  --agent <agent-id> \
  --scopes '<comma-separated-scopes>'
```

Default scope sets per role:

- `coordinator-agent`: `20-daily,30-decisions,50-external,50-knowledge,70-runbooks,80-error-patterns,90-inbox`
- `coder-agent`: `30-decisions,50-knowledge,70-runbooks,80-error-patterns,90-inbox`
- `marketer-agent`: `20-daily,50-knowledge,90-inbox`
- `researcher-agent` (recall-only): `--scopes '' --read-scopes '*'` (no write folders, reads everything)

The script prints the token **once**. Save it to your password manager. **Do not reuse tokens across agents** — each one has its own identity row for audit purposes.

---

## Step 13 (Path B only): wire the Bearer into `.mcp.json`

The word `CHANGE_ME` (left by step 11) stands for the token in two files of `~/.claude-lab/<agent-id>/.claude/`: `.mcp.json` and `agent.env` (the start hook reads that one). Replace it in both with the token from step 12. `.mcp.json` should end up looking like:

```json
{
  "mcpServers": {
    "gbrain-memory": {
      "type": "http",
      "url": "https://mcp.example.com/memory/mcp",
      "headers": { "Authorization": "Bearer <actual-token>" }
    },
    "gbrain-recall": {
      "type": "http",
      "url": "https://mcp.example.com/recall/mcp",
      "headers": { "Authorization": "Bearer <actual-token>" }
    },
    "gbrain-swarm": {
      "type": "http",
      "url": "https://mcp.example.com/swarm/mcp",
      "headers": { "Authorization": "Bearer <actual-token>" }
    }
  }
}
```

`chmod 600` both files.

Add per-workspace memory-rotation crons (one set per agent — keep them on separate lines so a failure in one workspace does not bleed into another):

```bash
WORKSPACE=~/.claude-lab/<agent-id>/.claude
(crontab -l 2>/dev/null; cat <<EOF
# memory rotation for <agent-id>
30 4 * * * AGENT_WORKSPACE=$WORKSPACE bash $WORKSPACE/scripts/rotate-warm.sh
0 5 * * * AGENT_WORKSPACE=$WORKSPACE bash $WORKSPACE/scripts/trim-hot.sh
0 6 * * * AGENT_WORKSPACE=$WORKSPACE bash $WORKSPACE/scripts/compress-warm.sh
0 21 * * * AGENT_WORKSPACE=$WORKSPACE bash $WORKSPACE/scripts/memory-rotate.sh
EOF
) | crontab -

crontab -l | grep "<agent-id>"
```

---

## Step 14 (Path B only): verify the workspace launches and recalls

```bash
source ~/.claude-lab/<agent-id>/.claude/agent.env
cd ~/.claude-lab/<agent-id>
claude --mcp-config .claude/.mcp.json
```

Start it from `~/.claude-lab/<agent-id>`, not from `.claude` inside it: Claude Code looks for `.claude/settings.json` (hooks) and `.claude/CLAUDE.md` under the folder you start it in. `--mcp-config` names the file with the brain's address.

Expected behaviour:

1. The CLI opens cleanly.
2. The SessionStart hook runs (you can confirm via `tail ~/.claude-lab/<agent-id>/.claude/logs/hooks.log`).
3. Ask the agent: "What is your role?" — it should respond with the role you set in step 11.
4. Ask the agent: "Recall recent entries from scope 50-external." — it should call `gbrain-recall.recent` and return results (at minimum, the URL you forwarded in step 10 of Path A).

If recall returns 0 results despite the brain having data:

- Re-check the Bearer in `.mcp.json` — it must be the token issued in step 12, not the placeholder, not the inbox-agent's, not another agent's.
- Test the brain directly with the command from step 7: `200` – fine, `401` – wrong token, no answer – firewall.
- Check the token is alive: `sudo -u gbrain psql -d gbrain -c "SELECT agent, can_write_scopes, revoked_at FROM agent_tokens WHERE agent='<agent-id>';"`. `revoked_at` should be `NULL`.

Repeat steps 11–14 for every additional agent the user wants. Each one is independent — a failure in one workspace does not affect the others.

---

## Ongoing operations

**Adding an agent.** `sudo -u gbrain /opt/gbrain/.venv/bin/python /opt/gbrain/scripts/issue-agent-token.py --agent <name> --scopes '...'`. Add the token to that agent's `.mcp.json`.

**Revoking an agent.** `sudo -u gbrain /opt/gbrain/.venv/bin/python /opt/gbrain/scripts/issue-agent-token.py --agent <name> --revoke`.

**Backing up.** Required. Messages, tasks, agent tokens and the audit log exist only in the database, and there is no command that rebuilds the database from the notes. On your computer, in the project folder:

```bash
ssh <USER>@<VPS_IP> 'sudo bash -s' < scripts/backup.sh
```

It copies the database, the notes, the settings and the keys into a folder in `/var/backups/gbrain/` on the server, checks the copy and prints where it is. If it prints `NO COPY WAS MADE`, the reason is in the line above. Old copies are not deleted: look at them with `sudo ls /var/backups/gbrain` now and then.

Download a copy from time to time: one that lies on the same server is lost together with it. To put a copy back, run `sudo bash /var/backups/gbrain/<folder>/restore.sh` on the server and then the installer. It brings back all of it or nothing, and keeps the database and the files it replaced; if it was cut off, run it again before anything else.

**Version and upgrading.** `cat /opt/gbrain/VERSION` shows what is installed. No such file means an install from before version 0.2.0. Steps, backup included: [upgrading.md](upgrading.md) (in Russian).

**Updating the bot on your computer.** `install-local.sh` never overwrites files that are already in `$INBOX_AGENT_HOME`, so your edits stay, and so do the old bot and hook. To update them, from a fresh copy of the repository:

```bash
export INBOX_AGENT_HOME="$HOME/.claude-lab/inbox-agent"
for file in bot.py hooks/save-to-raw.sh scripts/compile.sh scripts/daily-digest.sh; do
  echo "=== $file"
  diff "$INBOX_AGENT_HOME/$file" "inbox-agent/$file" || true
done
```

For each file: if the differences are only new features, copy it (`cp -p "$INBOX_AGENT_HOME/bot.py" "$INBOX_AGENT_HOME/bot.py.bak" && cp inbox-agent/bot.py "$INBOX_AGENT_HOME/bot.py"`). If you edited it yourself, keep your copy and move the new lines into it by hand. Then run `bash scripts/install-local.sh` again (it installs new Python packages) and restart the bot. The new bot does not start without `PRINCE_CHAT_ID` in `$INBOX_AGENT_HOME/.env`.

**Re-embedding the vault** (after model change or vault rebuild). Stop the worker, clear the chunks (and their queue), re-enqueue every document, restart the worker:

```bash
sudo systemctl stop gbrain-ingest-worker
sudo -u gbrain psql -d gbrain <<'SQL'
TRUNCATE chunks;
TRUNCATE embedding_jobs;
INSERT INTO embedding_jobs (doc_id, status) SELECT id, 'pending' FROM documents ON CONFLICT DO NOTHING;
SQL
sudo systemctl start gbrain-ingest-worker
```

The worker re-chunks and re-embeds every document. Takes 1–10 minutes per 10k documents on a 4-vCPU box. `documents.body` is the canonical source — no markdown re-read needed.

**Rotating tokens.** Issue a new token for the same agent and put it into the agent's `.mcp.json`. The old token stops working at once, so there is nothing to revoke afterwards. Steps: `docs/security.md`, "Token issuance and rotation".

**Log rotation.** systemd journal handles VPS logs (`journalctl --vacuum-time=30d` to enforce retention). Local inbox-agent logs grow in `${INBOX_AGENT_HOME}/logs/`. Rotate with `logrotate` or a daily `truncate -s 0`.
