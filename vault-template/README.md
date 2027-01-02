# Vault template

This directory is a **template** for the shared vault that all your agents read from and write to. `scripts/install.sh` does **not** copy it: on the server it creates an empty `${INSTALL_DIR}/vault/`, and each folder appears there with its first note. Use this tree to see what goes where.

## Layout

The vault uses a Johnny-Decimal style numeric prefix to keep folders sortable and stable across agents. Each folder has a single purpose; agents pick a folder based on what they are writing, not who is writing.

| Folder | Purpose | Typical author |
|---|---|---|
| `10-strategy/` | Long-term mission, milestones, north-star artifacts | owner, coordinator-agent |
| `10-system/` | System configs, infra notes, environment topology | coder-agent, reviewer-agent |
| `20-daily/` | Cross-agent daily timeline (append-only log) | every agent |
| `20-metrics/` | Monitoring exports, KPI snapshots, dashboards | inbox-agent, coordinator-agent |
| `30-decisions/` | Immutable decision notes with full context | every agent (most trafficked) |
| `40-projects/` | Active initiatives, PROJECT.md files, status | coordinator-agent, coder-agent |
| `50-external/` | Scout sources: forwards, articles, channels, social posts | inbox-agent |
| `50-knowledge/` | Compiled artifacts, documentation for other agents | inbox-agent, coordinator-agent |
| `60-tasks/` | Task-board snapshots, archived task histories | coordinator-agent |
| `70-runbooks/` | How-to playbooks: deploy, rollback, incident response | coder-agent, reviewer-agent |
| `80-error-patterns/` | Incidents + fixes (recall weight of the type 3.0×) | every agent |
| `90-inbox/` | Handoffs between agents, state-machine messages | every agent |

## How indexing works

The `ingest_worker` service is **not** a filesystem watcher. The canonical write path is `memory_mcp` — when an agent calls a `create_*_note` / `update_document` tool, memory-mcp:

1. Parses the frontmatter (YAML between `---` markers).
2. Writes the markdown file to disk under `${VAULT_ROOT}/<scope>/...`.
3. Upserts the `documents` row (path, body, body_tsv generated, sha256, source_type, agent, scope, frontmatter JSONB).
4. Enqueues an `embedding_jobs` row.

The ingest worker then pops the job, splits the body into chunks (word-window, currently `WINDOW_SIZE_DEFAULT=500` / `OVERLAP_DEFAULT=50`; token-aware chunking is a follow-up), computes a 1024-dim FastEmbed `multilingual-e5-large` vector per chunk, and upserts rows into `chunks` (one per slice) keyed by `(doc_id, position)` with `chunk_hash` for idempotent re-runs.

Read-side queries (`recall_mcp.recall(...)`) combine vector cosine similarity over `chunks.embedding`, full-text rank over `chunks.content_tsv`, and a weight per note type. Notes of type `error-pattern` carry weight `3.0` so past incidents bubble to the top — this is the most useful signal for «have we hit this before?».

> **Note:** files dropped directly onto the filesystem (`vim vault/30-decisions/foo.md`) will **not** appear in recall — there is no inotify watcher. Save notes with the `create_*` tools. A file you already put there by hand gets into the index when you pass its text to `update_document(path=..., body=...)` (visible with `GBRAIN_TOOLS=all`; not for `30-decisions/` and `80-error-patterns/`, which cannot be edited). See `docs/troubleshooting.md`.

## File naming convention

```
{folder}/{YYYY-MM-DD}-{slug}.md
```

Examples:

```
30-decisions/2026-05-16-postgres-pgvector-index-strategy.md
70-runbooks/2026-05-16-deploy-staging-rollback.md
80-error-patterns/2026-05-16-mcp-stateless-headers-lost.md
```

Use lowercase, hyphens for spaces, no special characters. Date is the day the file was created (immutable). Slug should be searchable — write it like a git commit subject.

## Frontmatter

Every file should start with YAML frontmatter. See `_templates/*.md` for canonical shapes. Minimum required fields:

```yaml
---
type: decision | runbook | error-pattern | external | note
created: '2026-05-16T10:00:00Z'
updated: '2026-05-16T10:00:00Z'
agent: <writing-agent-name>
tags: []
related: []
---
```

## Adding new folders

The list of folders is fixed in the code. A new top-level folder needs a change in `services/memory_mcp/path_guard.py` (`ALLOWED_SCOPES`) and in this table, and a note type with its own weight needs a line in `services/recall_mcp/source_weights.py`.

## Git workflow

The installer does not make the vault a git repository. If you want a history of changes, run `git init` in the vault yourself and commit on a schedule. Back up the database too: [docs/setup.md](../docs/setup.md).

## See also

- `_templates/` — copy these when starting a new note
- `migrations/` — schema for the indexed tables
- `docs/architecture.md` — full data flow diagram
