# Hooks -- agent-template

Bash hooks wired into Claude Code via `templates/settings.json.template`. They
run inside the `~/.claude-lab/<agent-id>/.claude/` workspace produced by
`install.sh`.

All hooks are **non-blocking**: any failure logs to `logs/hooks.log` and exits 0
so the harness is never stalled.

## Hooks

| File | Hook event | Purpose |
|---|---|---|
| `session-start-hook.sh` | `SessionStart` | Log session start; optionally call `scripts/gbrain-recall-on-start.sh` to pull top-N relevant items from shared gbrain into `core/hot/recent.md`. |
| `stop-hook.sh` | `Stop` (end of each turn) | Append the first 200 characters of the answer to `core/hot/recent.md`, with keys and passwords hidden by `redact.py`. With `STOP_HOOK_VERBOSE=1` also append the whole event to `logs/verbose-YYYY-MM-DD.jsonl`. |
| `precompact-hook.sh` | `PreCompact` | Snapshot `core/hot/recent.md` to `core/hot/pre-compact/recent-<ts>.md`; keep newest `KEEP_SNAPSHOTS` (default 10). |

## Environment

Hooks read these env vars (all optional):

| Var | Used by | Default |
|---|---|---|
| `AGENT_WORKSPACE` | all | derived from script path (`hooks/..`) |
| `AGENT_ID` | all | derived from workspace parent dir |
| `MCP_HOST` | session-start | unset -> skip recall |
| `AGENT_BEARER` | session-start | unset -> skip recall |
| `RECALL_LIMIT` | session-start (-> recall script) | 5 |
| `KEEP_SNAPSHOTS` | precompact | 10 |
| `STOP_HOOK_VERBOSE` | stop | 0; `1` keeps the whole event of every turn in `logs/` |

`install.sh` can write `MCP_HOST` / `AGENT_BEARER` to a per-agent rc file that
you `source` before launching Claude Code, or you can export them in your
shell profile.

## redact.py

`install.sh` puts `redact.py` next to the hooks. It is a copy of
`services/shared/redact.py`, the filter the server uses for messages between
agents. `stop-hook.sh` needs it: without it the hook saves a note about the
missing file instead of the answer. The filter recognises keys by their shape
and by the word in front of them; a password made of ordinary words passes.

## Wiring

`install.sh` copies `templates/settings.json.template` to
`~/.claude-lab/<agent-id>/.claude/settings.json` and renders the `{{AGENT_ID}}`
placeholder. Claude Code picks up that settings file automatically when launched
from inside the workspace.

## Logs

- `logs/hooks.log` -- one line per hook invocation
- `logs/verbose-YYYY-MM-DD.jsonl` -- one JSON object per turn, only with `STOP_HOOK_VERBOSE=1`

`core/hot/pre-compact/` holds the rotating PreCompact snapshots.
