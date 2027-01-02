# Architecture

How the system works, in enough detail that you can debug it and extend it without guessing.

---

## Overview

Three MCP services on a VPS, a local Telegram bot on your workstation, a markdown vault for the notes, Postgres + pgvector for their indexed copy and for everything that is not a note, and an ingest worker that computes the vectors. A fourth MCP service, the task board (`task_mcp`, port 8769), is installed but not started: [task-mcp-integration.md](task-mcp-integration.md).

```
                              local                      VPS
                  +---------------------+   +-----------------------------+
                  |  inbox-agent        |   |  Caddy (TLS, optional)      |
  Telegram -----> |  Telegram bot       |-->|     /memory/mcp -> :8767    |
  forwards        |  dual-write hook    |   |     /recall/mcp -> :8768    |
                  |  cron: compile,     |   |     /swarm/mcp  -> :8766    |
                  |        daily-digest |   |                             |
                  |  raw/  (local fs)   |   |  memory_mcp   recall_mcp    |
                  +---------------------+   |  swarm_mcp    ingest-worker |
                                            |                             |
                                            |  Postgres 16 + pgvector     |
                                            |    agent_tokens             |
                                            |    audit_log                |
                                            |    delivery_outbox          |
                                            |    documents (body + tsv)   |
                                            |    chunks (content + vec)   |
                                            |    embedding_jobs           |
                                            |                             |
                                            |  /opt/gbrain/vault/  (md)   |
                                            +-----------------------------+
```

Every note is stored twice: as a markdown file and as text in `documents`. Vectors and chunks can be recomputed from `documents`. Messages, tasks, tokens and the audit log exist only in Postgres, and no command here rebuilds the database from the markdown files, so back up both.

---

## The three MCP services

All three speak MCP over HTTP using FastMCP's `streamable-http` transport. They each have their own systemd unit, their own port, and their own scope of behaviour. They share `services/shared/` for auth, DB, and audit logging.

### `memory_mcp` (port 8767)

**Purpose:** the only path through which new markdown files are written into the vault and registered in Postgres.

**Tools exposed (write only):**

| Tool | Scope | What it writes |
|---|---|---|
| `create_decision_note` | `30-decisions` | Decision records (context, decision, consequences, alternatives) |
| `create_runbook_note` | `70-runbooks` | Operational runbooks (incident response, deploy procedures) |
| `create_error_pattern_note` | `80-error-patterns` | Recurring failure modes (trigger, prevention rule, details) |
| `create_external_note` | `50-external` | External content: URLs, transcripts, screenshots, voice-to-text |
| `create_handoff` | `90-inbox` | Inter-session handoff notes |
| `append_daily_log` | `20-daily` | Daily journal entry append |
| `supersede_decision` | `30-decisions` | Mark an old decision as superseded, link to the new one |
| `update_document` | the folder of the file | Replace the body of an existing note by path. Decisions and error patterns are refused: they are not edited |
| `update_index` | the folder itself | Rebuild the `_index.md` page of a folder from its children |

**Auth contract:** every call requires `Authorization: Bearer <token>`. The token's sha256 is looked up in `agent_tokens`; the `agent` and `can_write_scopes` columns determine identity and what folders the call may write into. Writing outside your scopes is refused: the tool answers with an error that names the missing scope.

The list above is the full `GBRAIN_TOOLS=all` set; the default shows five of these tools ([overview.md](overview.md#какие-инструменты-видит-агент), in Russian). Six `slot_*` tools (small private notepads) come with the full set too.

**AuthCaptureMiddleware:** see "Auth model" below. The middleware reads the header per-request and stashes it in a `ContextVar` that the tool handler retrieves. Do not "simplify" this by reading the header inside `_extract_token` — under FastMCP's stateless-HTTP mode the headers do not propagate to the tool context.

### `recall_mcp` (port 8768)

**Purpose:** the only path agents use to search and read from the vault.

**Tools exposed (read only):**

| Tool | Behaviour |
|---|---|
| `recall(query, limit=5, scopes?, agent_filter?, source_types?)` | Hybrid search — vector + FTS + RRF + temporal decay + source_weights |
| `recent(scope, limit=10)` | Most recently updated notes of one folder; `scope` is required |
| `related(path, limit=5)` | Notes linked with this one by `[[path]]` or `related:`, in both directions |
| `get(path)` | One note's full body + metadata |
| `reindex_check()` | Notes whose file is missing or differs from the copy in `documents` (`GBRAIN_TOOLS=all`) |
| `stats()` | Notes per scope, last update, pending embedding jobs, chunk count (`GBRAIN_TOOLS=all`) |

**No writes ever.** A compromised recall token leaks data (bad) but cannot corrupt the vault. A compromised memory token can write garbage (worse). Issue recall-only tokens to research agents that should not be allowed to write.

### `swarm_mcp` (port 8766)

**Purpose:** an event bus for inter-agent messaging. One agent can dispatch a task to another, ack it, broadcast to many, or escalate.

**Tools exposed:**

| Tool | Behaviour |
|---|---|
| `notify(to_agent, payload, task_id?, max_attempts=5)` | Put a message for one agent into the `delivery_outbox` table. An own `task_id` may have up to 128 characters; the same message with the same id is stored once, a different message with a used id is refused |
| `ack(task_id)` | Close a delivery addressed to the caller; `acked: false` if it is someone else's or already closed |
| `escalate(to_agent, payload, reason)` | `notify` marked as high priority, with 10 attempts |
| `broadcast(agents, payload)` | `notify` to several agents |
| `list_my_pending(limit=20)` | The caller's undelivered messages |
| `list_recent_deliveries(limit=50, status_filter?)` | Recent deliveries the caller sent or received, message text included; of **all** agents with the `swarm-all` right |
| `get_delivery(task_id)` | One delivery by id, with the same limit |
| `stats()` | Number of deliveries per status, with the same limit |

The default `core` set shows `notify` and `ack`; the rest needs `GBRAIN_TOOLS=all`.

Delivery is at-least-once. A separate worker posts each message to the address of the recipient from `AGENT_GATEWAYS`; an HTTP 2xx answer closes the delivery, a failed request is repeated after 10, 20, 40 and 80 seconds, a 4xx answer other than 429 fails it at once. The same message may arrive twice: the recipient should compare the `task_id`. The worker builds the text the agent sees; it leaves out fields that start with `_` and hides what looks like a key or a password, in fields and inside the text (`services/shared/redact.py`).

---

## The vault

Plain markdown on a filesystem, mounted at `${VAULT_ROOT}` (default `/opt/gbrain/vault/`). 12 folders, each with its own purpose:

| Folder | Purpose |
|---|---|
| `10-strategy/` | Long-horizon plans, OKRs, north-star definitions |
| `10-system/` | How the system itself is configured (your own ops notes) |
| `20-daily/` | One file per day, append-only |
| `20-metrics/` | Numeric snapshots (subscriber counts, MRR, conversion rates) |
| `30-decisions/` | One file per architectural or product decision |
| `40-projects/` | Per-project working notes (status, blockers, deliverables) |
| `50-external/` | Content forwarded into the inbox (URLs, voice notes, screenshots) |
| `50-knowledge/` | Curated explanations of topics (vs. raw external content) |
| `60-tasks/` | Notes about tasks. Not the task board: that lives in Postgres |
| `70-runbooks/` | Step-by-step procedures (deploy, restore, on-call) |
| `80-error-patterns/` | Recurring problems with their resolutions |
| `90-inbox/` | Handoff notes between agents and sessions |

**Why markdown?** Three reasons. (1) Human-editable in any text editor without depending on this stack. (2) Durable — the notes stay readable even without the database, though search needs it: keep a `pg_dump` as well. (3) Diffable — `git` works natively, you can review your agents' writes the same way you review code.

**Folders, scopes and tools.** A scope in a token is the name of a folder. These folders have a tool that creates notes in them: `20-daily`, `30-decisions`, `50-external`, `70-runbooks`, `80-error-patterns`, `90-inbox`. The other six (`10-strategy`, `10-system`, `20-metrics`, `40-projects`, `50-knowledge`, `60-tasks`) have none yet: the right to them allows `update_document` and `update_index` on notes that are already there, nothing more.

**Rights that are not folders:**

| Scope | What it opens |
|---|---|
| `10-tasks` | The task board (`task_mcp`): changing tasks with write, reading them with read. The folder `60-tasks` does **not** give this right |
| `swarm` | Sending and acknowledging messages, for a token that writes to no folder |
| `swarm-all` | With read: the messages of all agents, not only one's own. Given only by name, `*` does not include it |
| `slots` | The `slot_*` tools |

**File naming:** the tools write `YYYY-MM-DD-<slug>.md`; external notes go into a subfolder per source, a daily log is `YYYY-MM-DD.md`, a handoff `<from>-to-<to>-YYYY-MM-DD.md`.

**Frontmatter:**

```yaml
---
type: decision
created: '2026-05-16T12:34:56Z'
updated: '2026-05-16T12:34:56Z'
agent: coordinator-agent
tags: [embeddings, vector-search]
related: []
---
```

The title is the first `#` heading of the note; the scope is the folder. `get` returns the frontmatter; `recall` returns path, type, score, snippet and scope.

---

## Auth model

**`agent_tokens` table:**

```sql
agent_tokens (
  agent              text primary key,
  token_sha256       text not null unique,
  can_write_scopes   text[] not null default '{}',
  can_read_scopes    text[] not null default '{*}',
  rate_limit_per_min integer not null default 60,
  created_at         timestamptz not null default now(),
  last_rotated       timestamptz not null default now(),
  revoked_at         timestamptz
)
```

**Token lifecycle:**

1. `sudo -u gbrain /opt/gbrain/.venv/bin/python /opt/gbrain/scripts/issue-agent-token.py --agent coordinator-agent --scopes '30-decisions,50-external,90-inbox'` generates a random 32-byte token, stores its sha256 in `agent_tokens`, and prints the raw token to stdout once.
2. The user stores the raw token in a password manager.
3. The agent's `.mcp.json` includes `Authorization: Bearer <token>` in every MCP server config.
4. To revoke, set `revoked_at = now()` on the row; the auth check excludes revoked tokens.

**Request flow:**

```
HTTP request --> AuthCaptureMiddleware --> FastMCP HTTP app --> tool handler
                  |                                                |
                  | reads Authorization header                     | calls _extract_token()
                  | writes to _REQUEST_AUTH ContextVar             | reads ContextVar
                  v                                                v
                  (ContextVar lives for the duration of the request)
```

**Why the middleware?** Under FastMCP's stateless-HTTP transport, the `ctx.request_context.request.headers` mapping is empty inside the tool handler. The headers are visible only at the ASGI layer. The middleware captures them at the ASGI layer and puts them in a `ContextVar` that tool handlers can read.

**Why no env fallback?** Earlier versions had an `MCP-FALLBACK-TOKEN` env variable used when no Authorization header was present. This silently misattributed every unauthenticated request to a single fallback agent — every other agent looked like the fallback. Identity is a security boundary. A missing header now returns 401 explicitly. No silent attribution.

---

## Recall — hybrid search, RRF, decay, source_weights

`recall(query, limit=5, scopes?, agent_filter?, source_types?)` executes the following pipeline. Folders the token may not read are left out from the first step on. Answers are cached for 90 seconds.

### Step 1: two parallel candidate sets

**Vector candidates:** embed the query with the same FastEmbed model used for ingestion (`multilingual-e5-large`, 1024 dims). Cosine search against `chunks.embedding` (one row per chunk, vector(1024)) using the HNSW index, joined back to `documents` by `chunks.doc_id`.

**Lexical candidates:** convert the query with `websearch_to_tsquery` and match it against `chunks.content_tsv` using the GIN index, ranked by `ts_rank_cd`.

### Step 2: Reciprocal Rank Fusion

```
rrf_score = 0.6 / (60 + vector_rank) + 0.4 / (60 + lexical_rank)
```

A note found in both lists gets both parts. The weights are `GBRAIN_RRF_WEIGHT_VEC` and `GBRAIN_RRF_WEIGHT_BM25`; if only one list has results, it gets the full weight.

### Step 3: source_weights

Multiply by the weight of the note type from `services/recall_mcp/source_weights.py`:

| Note type | Weight |
|---|---|
| `error-pattern` | 3.0 |
| `decision` | 2.0 |
| `runbook`, `protocol` | 1.5 |
| `project` | 1.2 |
| `external`, `knowledge`, any other | 1.0 |
| `daily` | 0.0 — never in the results |

A question about a past failure should meet the error pattern first. Tune the numbers for your usage and restart `gbrain-recall-mcp`.

### Step 4: temporal decay

Multiply by age since the last update:

| Updated | Factor |
|---|---|
| less than 24 hours ago | 1.5 |
| less than 7 days ago | 1.2 |
| less than 30 days ago | 1.0 |
| earlier | 0.9 |

### Step 5: limit and linked notes

Take the top `limit` results. With `GBRAIN_DIVERSIFY_MAX` above 0, one folder gets at most that many places while others have candidates. Then the notes those results link to with `[[path]]` are added with a fixed score of 0.5, so an answer can be longer than `limit`. Links lead only into the folders of this search.

---

## Ingest worker

A separate process (`gbrain-ingest-worker.service`) that consumes the `embedding_jobs` queue and keeps `chunks.embedding` in sync with `documents.body`.

**Loop:**

1. Poll `embedding_jobs` where `status = 'pending'` using `FOR UPDATE OF ej SKIP LOCKED`: only the job row is locked, so a note can be edited while it is being embedded. If it was edited meanwhile, the job stays pending and runs again with the new text.
2. For each job, look up the matching `documents` row (`doc_id`).
3. Chunk the body — current implementation splits the body into word-windows (defaults: `WINDOW_SIZE_DEFAULT=500` words, `OVERLAP_DEFAULT=50`). Token-level chunking via FastEmbed's tokenizer is a known follow-up.
4. Embed each chunk with FastEmbed `multilingual-e5-large` (1024 dims).
5. Upsert into `chunks` keyed by `(doc_id, position)`; store `chunk_hash` to make re-runs idempotent.
6. Mark the job `status = 'completed'` (the table keeps one row per document and status, so the previous outcome is replaced) and take the next one. One job is one transaction; the worker sleeps only when the queue is empty.

**Where do jobs come from?** Today, only `memory_mcp` writes them: every successful `create_*_note` / `update_document` call performs `_queue_embedding(doc_id)`. Files dropped directly into `${VAULT_ROOT}` on the filesystem are **not** automatically picked up — there is no inotify watcher in this distro. If you want to index a file you wrote by hand, insert its text into `documents` and a row into `embedding_jobs`: [troubleshooting.md](troubleshooting.md). `update_document` works only for notes the database already knows.

**Idempotency:** the sha256 check makes the worker safe to restart, safe to run on a freshly restored vault, and safe to point at an existing populated DB.

**Failure handling:** an embedding error (e.g. model not downloaded) is logged, the job is marked `failed` and the queue goes on. A `failed` job is queued again after 10 minutes. If the database connection is lost the worker exits and systemd restarts it.

**FastEmbed model:** `intfloat/multilingual-e5-large`, 1024 dims, runs on CPU. The installer downloads it once (about 2 GB) into `/var/lib/gbrain/fastembed`.

---

## Inbox-agent — dual-write pattern

The local Telegram bot daemon (`inbox-agent/bot.py`, python-telegram-bot polling) is the only ingestion path you actively touch. On each inbound message it calls the hook (`inbox-agent/hooks/save-to-raw.sh`) synchronously, replies with a short ack, and exits the handler. The hook executes:

1. Write the raw message (text + metadata) to a local file under `${INBOX_AGENT_HOME}/raw/YYYY-MM/<type>/<slug>.md`.
2. Immediately attempt to call `memory_mcp.create_external_note` with the same content. The note goes to `50-external`; the agent name comes from the token.

The local write comes first, so it survives when the network is down or the brain is unreachable. The shared write is **not** repeated later: the bot says that the shared memory did not take the message, and you forward it again.

**Why dual-write?**

- Resilience: a single network blip does not lose a forward.
- Reviewability: the raw folder is a chronological audit trail you can read independently of the brain.

**Compile cycle:** every 15 minutes, `inbox-agent/scripts/compile.sh` walks `raw/` for files with `compiled: false`, asks Sonnet for a structured note, writes it to `${INBOX_AGENT_HOME}/compiled/<type>/<slug>.md` and flips the flag to `compiled: true`. Both stay on your computer: compiled notes are not sent to the shared memory. The original raw file stays in place as an audit trail.

**Daily digest:** at 09:00 UTC, `inbox-agent/scripts/daily-digest.sh` takes the local `compiled/` notes of the last 26 hours (the shared memory is not asked), asks Sonnet for an HTML digest using `inbox-agent/prompts/digest.prompt.md` + `inbox-agent/config/digest-template.html`, and sends it to the user's Telegram via the Bot API.

---

## Skill bundle

The `skills/` folder is a vendored set of optional ingestion skills your agents can invoke per content type. Each skill is self-contained:

| Skill | Triggers on | What it does |
|---|---|---|
| `transcript/` | YouTube URLs | Fetches transcript via Loore (`yt_transcript`) |
| `markdown-new/` | Generic web URLs | Clean markdown extraction via readability |
| `groq-voice/` | Audio attachments | Whisper transcription via Groq |
| `twitter/` | x.com / twitter.com URLs | Thread reading via SocialData |
| `instagram-superpower/` | instagram.com URLs | Instagram analytics via Loore |
| `perplexity-research/` | Explicit `/research` command | Sonar web research |
| `agent-browser/` | Explicit invocation | Headless Chrome via CDP for sites the others miss |
| `mcp-builder/` | Explicit invocation | Helper for building new MCP servers |
| `telegram-chip/` | Telegram user-account access | MTProto bridge for reading personal Telegram |

**Adding a skill:** create a directory under `skills/<your-skill>/` with a `SKILL.md` (the prompt the agent reads to understand when and how to use it), an optional `scripts/` folder for shell helpers. To make the bot recognise a new kind of link, edit the rules in `inbox-agent/hooks/save-to-raw.sh`; `config/classifier.yaml` is only a readable copy of them. See `skills/README.md` for the contract details.

---

## Agent workspace layer (Path B)

This section covers the **optional** per-agent workspace layer produced by `agent-template/install.sh`. If you installed Path A only (brain + inbox-agent), you can skip this section. If you installed Path B (brain + N personal Claude Code agents), this is how each of those agents is structured and how they talk to the brain.

### What an agent workspace is

A workspace is a self-contained Claude Code agent home directory at `~/.claude-lab/<agent-id>/.claude/`. It contains the agent's SOUL (its identity prompt), its operational rules, its layered memory, its hooks, and its `.mcp.json` wired to the shared brain. One workspace = one agent identity. Multiple workspaces share **one** brain — that is the design.

The skeleton:

```
~/.claude-lab/<agent-id>/.claude/
├── CLAUDE.md              # SOUL — identity, role, style, boundaries (always loaded)
├── settings.json          # env vars, hooks registration, permissions
├── .mcp.json              # MCP server config — brain memory/recall/swarm + Bearer
├── core/
│   ├── USER.md            # Owner profile (always loaded via @include)
│   ├── rules.md           # Operational rules (always loaded via @include)
│   ├── AGENTS.md          # Agent directory (Read tool, NOT loaded at startup)
│   ├── MEMORY.md          # Cold memory, lessons index (Read on demand)
│   ├── LEARNINGS.md       # Lesson archive from mistakes (Read on demand)
│   ├── warm/
│   │   └── decisions.md   # Key decisions, last ~14 days (always loaded)
│   └── hot/
│       ├── handoff.md     # Note for the next session (always loaded; you or the agent write it)
│       ├── recent.md      # Log of turns (NOT loaded into session)
│       └── archive/       # Old logs rotated out by date
├── tools/
│   └── TOOLS.md           # Tool/service directory (Read on demand)
├── skills/                # Skills bundle (subset of repo `skills/`)
├── hooks/                 # Shell scripts triggered by Claude Code events
│   ├── stop-hook.sh
│   ├── session-start-hook.sh
│   └── precompact-hook.sh
├── scripts/               # Memory-rotation scripts (run by cron)
│   ├── memory-rotate.sh
│   ├── trim-hot.sh
│   ├── rotate-warm.sh
│   ├── compress-warm.sh
│   └── gbrain-recall-on-start.sh
└── logs/                  # Per-script log files (chmod 600)
```

Every file in `templates/` is rendered with the user's answers at install time (agent id, role, owner name, MCP host, bearer, model). The hooks and scripts are copied verbatim and `chmod +x`ed.

### The 4-layer local memory model

Within a workspace, memory lives in four tiers from fastest to slowest. The split matters because Claude Code's working window is bounded and not every memory file should occupy permanent context space.

```
IDENTITY ───── always in context  (CLAUDE.md + core/USER.md + core/rules.md)
WARM 14d ───── always in context  (core/warm/decisions.md)
HOT ────────── handoff at startup (core/hot/handoff.md)
COLD ───────── Read tool on demand (core/MEMORY.md, core/LEARNINGS.md, tools/TOOLS.md)
SHARED BRAIN ─ MCP on demand     (gbrain via .mcp.json — recall.*, memory.*, swarm.*)
```

- **IDENTITY** — who the agent is, who its owner is, what its operational rules are. Small (~6–8 KB total), loaded via `@include` at every session start.
- **WARM (decisions.md)** — material decisions made in the last ~14 days. Compact (~2–4 KB). Always loaded so the agent never "forgets" what was decided last week.
- **HOT (handoff.md)** — what the next session should know. Loaded via `@include`. Nothing fills it automatically: ask the agent to write it before you finish. `recent.md` is the log of turns; it is **not** loaded, the agent reads it with the `Read` tool.
- **COLD** — `MEMORY.md`, `LEARNINGS.md`, `TOOLS.md`, `AGENTS.md`. Not loaded automatically. The agent reads them with the `Read` tool when relevant. This keeps the startup payload under ~3% of a typical 400k working window.
- **SHARED BRAIN** — everything in the gbrain vault. Accessed via the 3 MCP servers in `.mcp.json`. The agent calls `recall.recall("query")` to find anything across history, or `memory.create_decision_note(...)` to write a new entry into the shared brain alongside its local `decisions.md`.

The agent does not "choose" which layer to use — the layers are wired so the right one is in front of it at the right time. CLAUDE.md is always in context. `handoff.md` is in context always. `decisions.md` is in context always. `MEMORY.md` is one Read away. Gbrain is one `recall` call away.

### How workspaces consume the shared brain (MCP)

The `.mcp.json` rendered at install time registers three MCP servers — one each for memory, recall, swarm:

```json
{
  "mcpServers": {
    "gbrain-memory": {
      "type": "http",
      "url": "<MCP_HOST>/memory/mcp",
      "headers": { "Authorization": "Bearer <AGENT_BEARER>" }
    },
    "gbrain-recall": {
      "type": "http",
      "url": "<MCP_HOST>/recall/mcp",
      "headers": { "Authorization": "Bearer <AGENT_BEARER>" }
    },
    "gbrain-swarm": {
      "type": "http",
      "url": "<MCP_HOST>/swarm/mcp",
      "headers": { "Authorization": "Bearer <AGENT_BEARER>" }
    }
  }
}
```

The bearer is per-agent (issued by `scripts/issue-agent-token.py --agent <agent-id> --scopes '...'`). The scope set the token has determines what the agent can write. A `coordinator-agent` token typically holds the full write set; a `researcher-agent` token might have an empty write set (recall only).

Inside Claude Code, this surfaces as three groups of tools the agent can call: `gbrain-memory.create_decision_note(...)`, `gbrain-recall.recall(...)`, `gbrain-swarm.notify(...)`, etc. No HTTP plumbing — Claude Code handles the JSON-RPC and the Bearer.

### How hooks glue local memory to the shared brain

Three hooks live in each workspace's `hooks/` and are registered in `settings.json`. They fire on Claude Code lifecycle events:

| Hook | Trigger | What it does |
|---|---|---|
| `session-start-hook.sh` | Claude Code session opens | Logs the start. If `agent.env` was loaded, runs `gbrain-recall-on-start.sh`: it searches the brain with the last lines of `handoff.md` (or `recent.md`) and puts the findings at the top of `core/hot/recent.md`. |
| `stop-hook.sh` | The agent finished an answer (Stop event) | Appends the first 200 characters of the answer to `core/hot/recent.md`, with keys and passwords hidden. This is **the** capture step — without it, no memory ever rotates. |
| `precompact-hook.sh` | Claude Code is about to compact the context | Copies `recent.md` to `core/hot/pre-compact/` and keeps the last 10 copies. |

No hook writes to the shared brain: a decision gets there only when the agent calls `create_decision_note`.

The Stop hook is the critical one. If it fails silently (a known antipattern in some headless `claude -p` modes), nothing rotates and the agent's memory drifts. Look into `core/hot/recent.md` after a session: the last answer should be there.

The memory-rotation scripts in `scripts/` are run by cron, not by hooks; `agent-template/install.sh` prints the lines, you add them (`setup.md`, step 13). They are the "slow loop", once a day each:

- `rotate-warm.sh` — moves entries of `decisions.md` older than 14 days to `core/MEMORY.md`.
- `trim-hot.sh` — when `recent.md` is over 10 KB, asks Sonnet to summarise entries older than 24 hours into `core/warm/decisions.md` and keeps the originals in `core/hot/archive/`.
- `compress-warm.sh` — asks Sonnet to shorten `decisions.md` once it has grown.
- `memory-rotate.sh` — archives `core/MEMORY.md` above 5 KB.

### Multi-agent scenarios

The whole point of Path B is that you can run multiple workspaces against one brain. The pattern:

- Each personal agent has its own `~/.claude-lab/<agent-id>/.claude/`.
- Each has its own Bearer in `agent_tokens`. `audit_log` attributes every write to the correct agent — never to a shared identity.
- Each has its own write scopes. `coordinator-agent` writes decisions; `marketer-agent` writes external notes; `researcher-agent` writes nothing.
- All read the **same** vault. A decision written by `coordinator-agent` shows up in `researcher-agent`'s recall the next time it queries.
- Agents that write can use `swarm_mcp` to notify each other (a recall-only one needs the `swarm` scope, see [security.md](security.md#messages-between-agents-and-the-task-board)): `coordinator-agent` calls `gbrain-swarm.notify(to_agent='coder-agent', payload={...})`, `coder-agent` polls `list_my_pending()` and acks when done.

What multiple workspaces do **not** share locally: their own hot/warm/cold tiers. `coordinator-agent`'s `handoff.md` is private to its workspace. If two agents need to share a piece of state, it goes into the brain via `gbrain-memory`, not via the local memory layer.

The global `~/.claude/CLAUDE.md` (user-level conventions) is read by **all** workspaces — it is the "house style" shared by every agent the user runs. Per-agent specifics live in the workspace's own `CLAUDE.md` (the SOUL).

For deeper coverage of multi-agent patterns (per-agent Telegram bots, role boundaries, escalation paths), see `agent-template/docs/MULTI-AGENT.md`.

---

## Data flow — end to end example

You forward a YouTube URL to your Telegram bot at 14:00:

1. **14:00** — The bot receives the message and runs `save-to-raw.sh`, which writes `${INBOX_AGENT_HOME}/raw/2026-05/<type>/<slug>.md`.
2. **A moment later** — The same script calls `memory_mcp.create_external_note`. The bot answers once both writes have been tried.
3. **On the server** — `create_external_note` writes the file under `50-external/`, a row in `documents` and a job in `embedding_jobs`. `recent` shows the note at once. The ingest worker computes the vectors within seconds, and then `recall` finds it by meaning.
4. **Within 15 minutes** — The compile job on your computer turns the raw file into a structured note in `compiled/`.
5. **15:00** — Your coordinator agent calls `recent(scope='50-external')`. The URL is there with `agent: inbox-agent`.
6. **Next day, 09:00 UTC** — The digest job sums up the compiled notes of the last 26 hours, and the bot sends it to you.

Total moving parts the user touches: forward a Telegram message. Everything else is automated.
