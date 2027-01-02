# Files Reference -- Complete Map

> **What this page is.** A description of the general agent layout, ported from [`public-architecture-claude-code`](https://github.com/qwwiwi/public-architecture-claude-code). It includes parts that are **not in this repository**: the Telegram gateway, the message bus, the script that fills `handoff.md`. What `agent-template/install.sh` really creates is in [SETUP-GUIDE.md](SETUP-GUIDE.md).

Every file in the agent workspace, its role, who fills it, when it loads, and access rules.

## Legend

- **Loads:** `always` = every session start, `on-demand` = Read tool / Skill tool, `never` = not loaded
- **Writer:** who creates/updates the file
- **Access:** who can read/modify

---

## Layer 1: Global (`~/.claude/`)

Shared across ALL agents on this machine. Loaded every session.

| File | Role | Loads | Writer | Access |
|------|------|-------|--------|--------|
| **CLAUDE.md** | Global rules, code conventions, git policy, project paths | always | operator (manual) | all agents read, only operator edits |
| **rules/bash.md** | Bash coding standards: `set -euo pipefail`, quoting | always | operator (manual) | all agents read, only operator edits |
| **rules/python.md** | Python standards: type hints, pathlib, Google docstrings | always | operator (manual) | all agents read, only operator edits |
| **rules/typescript.md** | TS standards: strict, no any, Zod, interfaces | always | operator (manual) | all agents read, only operator edits |

**Who can touch:** Only the operator. Agents NEVER modify global files.

---

## Layer 2: Identity (`{workspace}/.claude/`)

Per-agent identity. Loaded every session via `@include` directives in CLAUDE.md.

| File | Role | Loads | Writer | Access |
|------|------|-------|--------|--------|
| **CLAUDE.md** | SOUL -- agent character, personality, principles, priorities, workflow rules. Contains `@include` directives that pull in other files | always | operator (manual) | agent reads, only operator edits |
| **core/AGENTS.md** | Operating rules: models, message bus paths, subagent config, cross-review rules, pipelines, analytics | on-demand (Read tool) | operator (manual) | agent reads, only operator edits |
| **core/USER.md** | Operator profile: name, timezone, channels, products, communication style | always (@include) | operator + agent (YELLOW) | agent updates with justification as operator evolves |
| **core/rules.md** | Boundaries: what agent can/cannot do, red zones, security, git policy, Telegram rules | always (@include) | operator (manual) | agent reads, only operator edits |
| **tools/TOOLS.md** | Infrastructure map: servers, SSH, Docker, systemd, ports, GitHub, secrets paths | on-demand (Read tool) | operator (manual) or agent with permission | agent reads, agent can suggest edits |

**Note:** AGENTS.md and TOOLS.md are NOT included at startup to save tokens (~18KB). Agents load them on-demand via Read tool when needed.

**Who can touch:** Operator only. These are the agent's constitution -- agent cannot self-modify identity.

---

## Layer 3: Memory -- WARM (`core/warm/`)

Rolling 14-day memory. Auto-compressed. Loaded every session.

| File | Role | Loads | Writer | Access |
|------|------|-------|--------|--------|
| **warm/decisions.md** | Recent architectural/operational decisions. Topic-based key facts, auto-compressed by Sonnet | always (@include) | **trim-hot.sh** (cron, appends summaries from HOT), **compress-warm.sh** (cron, re-compresses), agent (during session for important decisions) | agent reads, cron writes, operator can edit |

**Lifecycle:**
1. `trim-hot.sh` (05:00 UTC) extracts old HOT entries -> appends to WARM as `## YYYY-MM-DD (auto-compressed)` sections
2. `compress-warm.sh` (06:00 UTC) re-compresses WARM if >4KB using Sonnet -> topic-based key facts
3. `rotate-warm.sh` (04:30 UTC) moves entries >14 days to COLD (MEMORY.md)
4. Agent can write important decisions during session

**Who can touch:** Cron scripts (automated), agent (append only), operator (full access).

---

## Layer 4: Memory -- HOT (`core/hot/`)

Rolling 24h journal. Every conversation turn recorded. Loaded every session.

| File | Role | Loads | Writer | Access |
|------|------|-------|--------|--------|
| **hot/handoff.md** | Compact extract from recent.md: last 10 conversation entries. Injected at session start for continuity without loading the full journal | always (@include) | **hook** (extracts last 10 from recent.md at session start) | agent reads, hook writes |
| **hot/recent.md** | Full conversation journal: timestamp, source tag, user snippet (200 chars), agent snippet (200 chars). Emergency trim at 20KB/600 lines | on-demand (Read tool) | **gateway.py** (`append_to_hot_memory()` with fcntl lock), **trim-hot.sh** (cron, compresses old entries) | agent reads, gateway writes, cron trims |

**Entry format:**
```
### YYYY-MM-DD HH:MM [source_tag]
**Operator:** user message snippet (200 chars max)
**Agent:** agent response snippet (200 chars max)
```

**Source tags:** `own_text`, `own_voice`, `forwarded`, `external_media`

**Who can touch:** Gateway (append via fcntl lock), cron (trim/compress), agent (read only). Operator can edit.

---

## Layer 5: Memory -- COLD (`core/`)

Archive. NOT loaded into session context. Accessed via Read tool when needed.

| File | Role | Loads | Writer | Access |
|------|------|-------|--------|--------|
| **MEMORY.md** | Permanent archive of decisions rotated from WARM (>14 days). May contain months of history | on-demand (Read tool) | **rotate-warm.sh** (cron, appends old WARM entries), **memory-rotate.sh** (cron, archives to monthly files) | agent reads on-demand, cron writes |
| **LEARNINGS.md** | Lessons from mistakes: context, what went wrong, correct approach, rule | on-demand (Read tool) | agent (during session when learning occurs) | agent reads/writes, operator reads |
| **archive/*.md** | Monthly archives (`2026-04.md`, `2026-03.md`). MEMORY.md archived here when >5KB | never (manual Read) | **memory-rotate.sh** (cron) | read-only archive |

**Who can touch:** Cron scripts (automated archival), agent (append learnings), operator (full access).

---

## Layer 6: Semantic Memory -- gbrain (L4)

NOT a file in the workspace.

The shared memory is the gbrain server from this repository. The agent reaches it through the MCP tools from its `.mcp.json`; its key is in the same file and is sent as `Authorization: Bearer <key>`.

| Direction | What happens |
|---|---|
| Session start | the `SessionStart` hook runs `scripts/gbrain-recall-on-start.sh`, which **reads**: it asks recall for the top matches and puts them into `core/hot/recent.md` |
| Search | the agent calls the `recall` tool |
| Save | the agent calls a tool such as `create_decision_note` or `append_daily_log` |

Nothing uploads HOT or WARM to gbrain by itself: what the others must know, the agent saves with a tool.

---

## Layer 7: Skills (`skills/`)

Callable skills. NOT loaded at session start. Loaded on-demand when Skill tool invoked.

| Path | Role | Loads | Writer | Access |
|------|------|-------|--------|--------|
| **skills/{name}/SKILL.md** | Skill definition: frontmatter (description, triggers), instructions, `$ARGUMENTS` | on-demand (Skill tool) | developer (manual) | agent reads when skill called |
| **skills/{name}/*.sh** | Shell scripts used by skill | on-demand (skill execution) | developer (manual) | agent executes |
| **skills/{name}/*.py** | Python scripts used by skill | on-demand (skill execution) | developer (manual) | agent executes |

**Example skills:** groq-voice, superpowers, gws, youtube-transcript, twitter, quick-reminders, markdown-new, excalidraw, datawrapper, perplexity-research

**Who can touch:** Developer/operator creates skills. Agent can use but not modify.

---

## Layer 8: Subagent Definitions (`agents/`)

MD files defining subagent behavior. NOT loaded at session start. Used when Agent tool spawns subagent.

| Path | Role | Loads | Writer | Access |
|------|------|-------|--------|--------|
| **agents/{name}.md** | Subagent definition: frontmatter (`model:`, `description:`), instructions | on-demand (Agent tool) | developer (manual) | parent agent reads when spawning |

**Who can touch:** Developer/operator creates. Agent reads when spawning subagents.

---

## Layer 9: Scripts (`scripts/`)

Cron jobs, utilities, automation. NOT loaded into context. Executed by cron or manually.

| File | Role | Runs | Writer |
|------|------|------|--------|
| **trim-hot.sh** | Compress HOT >24h entries via Sonnet | cron 05:00 UTC daily | developer |
| **compress-warm.sh** | Re-compress WARM via Sonnet if >4KB | cron 06:00 UTC daily | developer |
| **rotate-warm.sh** | Move WARM >14d to COLD | cron 04:30 UTC daily | developer |
| **memory-rotate.sh** | Archive COLD >5KB to monthly files | cron 21:00 UTC daily | developer |

**Who can touch:** Developer/operator creates and maintains. Cron executes. Agent can read but should not modify without permission.

---

## Layer 10: Secrets (`secrets/`)

Credentials. NEVER loaded into context. NEVER committed to git. NEVER logged.

All secrets in ONE shared folder: `~/.claude-lab/shared/secrets/`

| Path | Role | Access |
|------|------|--------|
| **.mcp.json**, **agent.env** (in the workspace, mode 600) | gbrain key of this agent | Claude Code and hooks read, agent NEVER outputs |
| **shared/secrets/telegram/bot-token-{agent}** | Telegram bot token (per bot) | gateway reads, agent NEVER outputs |
| **shared/secrets/db-service-account.json** | Database service account | message bus reads, agent NEVER outputs |
| **shared/secrets/groq-api-key** | Groq Whisper API key | transcription reads, agent NEVER outputs |

**Who can touch:** Operator only. Agent NEVER reads content, NEVER copies between servers, NEVER commits, NEVER outputs to stdout/stderr.

---

## Layer 11: Gateway (`shared/gateway/`)

Telegram router. Shared across agents. NOT loaded into agent context.

| File | Role | Writer | Access |
|------|------|--------|--------|
| **gateway.py** | Main router: Telegram polling -> Claude subprocess -> response -> memory | developer | developer edits, systemd runs |
| **config.json** | Agent configs: bot token path, workspace, model, timeout, env vars | developer/operator | developer edits |
| **state/sid-{agent}-{chat}.txt** | Session ID persistence | gateway (auto) | gateway reads/writes |
| **media-inbound/*.ogg** | Downloaded voice/media files | gateway (auto) | agent reads via path, auto-cleanup |

**Who can touch:** Developer maintains code. Gateway auto-manages state and media. Agent reads media paths but doesn't modify gateway.

---

## Summary: Context Budget

### Always loaded (every session start)

| File | Size | Tokens (~) |
|------|------|------------|
| ~/.claude/CLAUDE.md | 7 KB | 3,200 |
| ~/.claude/rules/*.md | 1 KB | 430 |
| CLAUDE.md (SOUL) | 8 KB | 3,500 |
| core/USER.md | 2 KB | 765 |
| core/rules.md | 4 KB | 1,935 |
| core/warm/decisions.md | 3 KB | 1,400 |
| core/hot/handoff.md | 1-4 KB | 450-1,800 |
| **TOTAL** | **26-29 KB** | **11,680-13,030** |

### On-demand (not in startup context)

| Resource | Size | When |
|----------|------|------|
| core/AGENTS.md | 5 KB | Agent needs models, subagents, pipelines (on-demand Read) |
| tools/TOOLS.md | 6 KB | Agent needs servers, infrastructure (on-demand Read) |
| core/hot/recent.md | 8-30 KB | Full journal, loaded by gateway (on-demand Read) |
| MEMORY.md (COLD) | 5+ KB | Agent needs old decisions |
| LEARNINGS.md | varies | Agent needs past mistakes |
| Skills (15) | ~50 KB total | Skill tool invocation |
| Scripts (30) | ~70 KB total | Never in context |
| gbrain | unlimited | `recall` tool |
| Secrets | <1 KB each | Never in context |

---

## Access Matrix

| File | Operator | Agent | Gateway | Cron | Other Agents |
|------|----------|-------|---------|------|--------------|
| Global CLAUDE.md | RW | R | - | - | R |
| SOUL CLAUDE.md | RW | R | - | - | **NO** |
| AGENTS.md | RW | R | - | - | **NO** |
| USER.md | RW | R | - | - | **NO** |
| rules.md | RW | R | - | - | **NO** |
| TOOLS.md | RW | R (suggest) | - | - | **NO** |
| warm/decisions.md | RW | R+append | - | RW | **NO** |
| hot/recent.md | RW | R | W (append) | RW | **NO** |
| MEMORY.md | RW | R+append | - | W | **NO** |
| LEARNINGS.md | RW | RW | - | - | **NO** |
| Skills | RW | R+execute | - | - | shared |
| Secrets | RW | **NEVER** | R | R | **NEVER** |
| gateway.py | RW | R | execute | - | - |
| config.json | RW | R | R | - | - |

**Key rule:** Each agent's workspace is **private**. Other agents CANNOT read another agent's core/, hot/, warm/, MEMORY.md, LEARNINGS.md without explicit operator permission.
