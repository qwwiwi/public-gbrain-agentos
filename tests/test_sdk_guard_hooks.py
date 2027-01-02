"""Tests for sdk-guard in agent-template hooks.

Each hook must short-circuit (exit 0, no side effects) when invoked as an
Agent SDK child:
  - env var: CLAUDE_SDK_CHILD=1
  - stdin payload (stop-hook only): {"entrypoint": "sdk-ts"}

We isolate side effects by setting AGENT_WORKSPACE to a tmp_path and asserting
that recent.md / snapshots / hooks.log are NOT touched in guarded paths.
"""
from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
HOOKS_DIR = REPO_ROOT / "agent-template" / "hooks"
STOP_HOOK = HOOKS_DIR / "stop-hook.sh"
SESSION_START_HOOK = HOOKS_DIR / "session-start-hook.sh"
PRECOMPACT_HOOK = HOOKS_DIR / "precompact-hook.sh"


def _make_ws(tmp_path: Path) -> Path:
    """Create a minimal workspace skeleton under tmp_path."""
    ws = tmp_path / "ws"
    (ws / "core" / "hot").mkdir(parents=True)
    (ws / "logs").mkdir(parents=True)
    return ws


def _run_hook(
    hook: Path,
    ws: Path,
    *,
    env_extra: dict[str, str] | None = None,
    stdin: str = "",
    with_redact: bool = True,
) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["AGENT_WORKSPACE"] = str(ws)
    env["AGENT_ID"] = "test-agent"
    # As agent-template/install.sh puts them into a workspace.
    hooks = ws / "hooks"
    hooks.mkdir(exist_ok=True)
    shutil.copy(hook, hooks)
    if with_redact:
        shutil.copy(REPO_ROOT / "services" / "shared" / "redact.py", hooks)
    if env_extra:
        env.update(env_extra)
    return subprocess.run(
        ["bash", str(hooks / hook.name)],
        input=stdin,
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
    )


# ---------------------------------------------------------------------------
# env-var guard tests (all three hooks)
# ---------------------------------------------------------------------------


def test_stop_hook_env_guard_exits_zero(tmp_path: Path) -> None:
    ws = _make_ws(tmp_path)
    proc = _run_hook(
        STOP_HOOK,
        ws,
        env_extra={"CLAUDE_SDK_CHILD": "1"},
        stdin='{"assistant_response":"should not be recorded"}',
    )
    assert proc.returncode == 0, proc.stderr
    # No side effects: recent.md must not exist (guard exited before mkdir)
    assert not (ws / "core" / "hot" / "recent.md").exists() or \
        (ws / "core" / "hot" / "recent.md").read_text() == ""
    # No verbose log either
    verbose_logs = list((ws / "logs").glob("verbose-*.jsonl"))
    assert verbose_logs == []


def test_stop_hook_env_guard_does_not_touch_hot_md(tmp_path: Path) -> None:
    ws = _make_ws(tmp_path)
    hot = ws / "core" / "hot" / "recent.md"
    hot.write_text("PREEXISTING\n")
    proc = _run_hook(
        STOP_HOOK,
        ws,
        env_extra={"CLAUDE_SDK_CHILD": "1"},
        stdin='{"assistant_response":"x"}',
    )
    assert proc.returncode == 0
    assert hot.read_text() == "PREEXISTING\n"


def test_session_start_hook_env_guard_exits_zero(tmp_path: Path) -> None:
    ws = _make_ws(tmp_path)
    proc = _run_hook(
        SESSION_START_HOOK,
        ws,
        env_extra={"CLAUDE_SDK_CHILD": "1"},
    )
    assert proc.returncode == 0, proc.stderr
    # No hooks.log written (guard exited before touch)
    assert not (ws / "logs" / "hooks.log").exists() or \
        (ws / "logs" / "hooks.log").read_text() == ""


def test_precompact_hook_env_guard_exits_zero(tmp_path: Path) -> None:
    ws = _make_ws(tmp_path)
    (ws / "core" / "hot" / "recent.md").write_text("data\n")
    proc = _run_hook(
        PRECOMPACT_HOOK,
        ws,
        env_extra={"CLAUDE_SDK_CHILD": "1"},
    )
    assert proc.returncode == 0, proc.stderr
    # Snapshot dir must not exist (guard exited before mkdir)
    snap_dir = ws / "core" / "hot" / "pre-compact"
    assert not snap_dir.exists() or list(snap_dir.iterdir()) == []


# ---------------------------------------------------------------------------
# stop-hook JSON entrypoint probe tests
# ---------------------------------------------------------------------------


def test_stop_hook_payload_sdkts_exits_zero(tmp_path: Path) -> None:
    """entrypoint=sdk-ts in stdin → guard trips, no recent.md append."""
    ws = _make_ws(tmp_path)
    proc = _run_hook(
        STOP_HOOK,
        ws,
        stdin='{"entrypoint":"sdk-ts","assistant_response":"hi"}',
    )
    assert proc.returncode == 0, proc.stderr
    hot = ws / "core" / "hot" / "recent.md"
    # recent.md is touched by mkdir+touch before payload read, so it may exist
    # but must be empty (no snippet appended).
    if hot.exists():
        assert "[stop-hook]" not in hot.read_text()
    # No verbose log line written
    verbose_logs = list((ws / "logs").glob("verbose-*.jsonl"))
    for vl in verbose_logs:
        assert vl.read_text() == ""


def test_stop_hook_payload_normal_runs_through(tmp_path: Path) -> None:
    """entrypoint=cli in stdin → guard does NOT trip, normal flow runs."""
    ws = _make_ws(tmp_path)
    proc = _run_hook(
        STOP_HOOK,
        ws,
        stdin='{"entrypoint":"cli","assistant_response":"normal flow"}',
    )
    assert proc.returncode == 0, proc.stderr
    hot = ws / "core" / "hot" / "recent.md"
    assert hot.exists()
    content = hot.read_text()
    assert "[stop-hook]" in content
    assert "normal flow" in content


def test_stop_hook_empty_stdin_runs_through(tmp_path: Path) -> None:
    """Empty stdin → fallback path engaged, exit 0, no JSON probe trip."""
    ws = _make_ws(tmp_path)
    proc = _run_hook(STOP_HOOK, ws, stdin="")
    assert proc.returncode == 0, proc.stderr
    # hooks.log should record "no stdin payload"
    log_path = ws / "logs" / "hooks.log"
    assert log_path.exists()
    assert "no stdin payload" in log_path.read_text()


def test_stop_hook_invalid_json_runs_through(tmp_path: Path) -> None:
    """Malformed JSON → guard probe fails parse, falls through to normal flow."""
    ws = _make_ws(tmp_path)
    proc = _run_hook(STOP_HOOK, ws, stdin="{not valid json")
    assert proc.returncode == 0, proc.stderr
    # recent.md should have a snippet (raw text fallback)
    hot = ws / "core" / "hot" / "recent.md"
    assert hot.exists()
    assert "[stop-hook]" in hot.read_text()


def test_stop_hook_records_what_the_agent_answered(tmp_path: Path) -> None:
    """The input is what Claude Code sends to a Stop hook."""
    ws = _make_ws(tmp_path)
    proc = _run_hook(
        STOP_HOOK,
        ws,
        stdin=(
            '{"session_id":"s","transcript_path":"/tmp/t.jsonl","cwd":"/tmp",'
            '"hook_event_name":"Stop","stop_hook_active":false,'
            '"last_assistant_message":"Moved the backup to 03:00."}'
        ),
    )
    assert proc.returncode == 0, proc.stderr
    assert "Moved the backup to 03:00." in (ws / "core/hot/recent.md").read_text(encoding="utf-8")


ANSWER = "Готово. I called it with Authorization: Bearer abc123def456 and it works."


@pytest.mark.parametrize(
    "stdin",
    [json.dumps({"last_assistant_message": ANSWER}),
     json.dumps({"messages": [{"content": ANSWER}]}),
     json.dumps({"last_assistant_message": "x" * 150 + " " + ANSWER}),
     "{broken json " + ANSWER],
    ids=["answer", "messages", "cut-in-the-middle", "invalid-json"],
)
def test_stop_hook_does_not_save_a_credential(tmp_path: Path, stdin: str) -> None:
    """recent.md is sent as a search query and logged at the next start."""
    ws = _make_ws(tmp_path)

    for verbose in ({}, {"STOP_HOOK_VERBOSE": "1"}):
        assert _run_hook(STOP_HOOK, ws, stdin=stdin, env_extra=verbose).returncode == 0

    saved = "".join(p.read_text(encoding="utf-8") for p in ws.rglob("*.md"))
    saved += "".join(p.read_text(encoding="utf-8") for p in (ws / "logs").iterdir())
    assert "abc123" not in saved
    assert "Готово" in saved


def test_stop_hook_keeps_the_whole_event_only_when_asked(tmp_path: Path) -> None:
    ws = _make_ws(tmp_path)
    event = json.dumps({"last_assistant_message": "Moved the backup.", "session_id": "s-1"})

    _run_hook(STOP_HOOK, ws, stdin=event)
    assert list((ws / "logs").glob("verbose-*")) == []

    _run_hook(STOP_HOOK, ws, stdin=event, env_extra={"STOP_HOOK_VERBOSE": "1"})
    (log,) = (ws / "logs").glob("verbose-*.jsonl")
    assert json.loads(log.read_text(encoding="utf-8"))["session_id"] == "s-1"
    assert log.stat().st_mode & 0o077 == 0


def test_stop_hook_without_the_filter_saves_no_text(tmp_path: Path) -> None:
    """Somebody updated the hook and did not copy the second file."""
    ws = _make_ws(tmp_path)

    done = _run_hook(
        STOP_HOOK, ws, stdin=json.dumps({"last_assistant_message": ANSWER}),
        env_extra={"STOP_HOOK_VERBOSE": "1"}, with_redact=False,
    )

    assert done.returncode == 0
    saved = (ws / "core/hot/recent.md").read_text(encoding="utf-8")
    assert "redact.py" in saved and "it works" not in saved
    assert list((ws / "logs").glob("verbose-*")) == []


def test_agent_installer_works_in_a_home_with_spaces(tmp_path: Path) -> None:
    """The printed commands are pasted into a shell, the hooks are run by one."""
    home = tmp_path / "Anna Maria's Mac"
    home.mkdir()
    env = {"PATH": os.environ["PATH"], "HOME": str(home), "LANG": "C.UTF-8"}
    done = subprocess.run(
        ["bash", str(REPO_ROOT / "agent-template" / "install.sh")],
        input="Homer\n" + "\n" * 30, env=env, capture_output=True, text=True, timeout=60,
    )
    assert done.returncode == 0, done.stderr[-2000:]
    workspace = home / ".claude-lab" / "homer" / ".claude"

    lines = done.stdout.splitlines()
    step = next(i for i, line in enumerate(lines) if "3. Launch agent" in line)
    launched = subprocess.run(
        ["bash", "-c", 'claude() { pwd; echo "$AGENT_ID $*"; }\n' + "\n".join(lines[step + 1 : step + 3])],
        env=env, capture_output=True, text=True, timeout=30,
    )
    assert launched.stdout.splitlines() == [
        str(workspace.parent), "homer --mcp-config .claude/.mcp.json"
    ], launched.stderr

    for line in lines:
        if "AGENT_WORKSPACE=" in line:  # cron
            setting, shell, script = shlex.split(line)[5:]
            assert setting == f"AGENT_WORKSPACE={workspace}"
            assert shell == "bash" and Path(script).is_file(), script

    hooks = json.loads((workspace / "settings.json").read_text(encoding="utf-8"))["hooks"]
    command = hooks["Stop"][0]["hooks"][0]["command"]
    subprocess.run(
        ["sh", "-c", command], input=json.dumps({"last_assistant_message": ANSWER}),
        env=env, text=True, check=True, timeout=30,
    )
    saved = (workspace / "core/hot/recent.md").read_text(encoding="utf-8")
    assert "Готово" in saved and "abc123" not in saved
