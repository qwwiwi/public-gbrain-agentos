"""The computer side: secrets stay private, and the documented bot launch works.

The shipped scripts are run as written; only the network programs (curl, pip,
crontab) and the Python venv are replaced.
"""
from __future__ import annotations

import os
import shlex
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

from tests.test_inbox_local_notes import _load_bot
from tests.test_issue_agent_token import _run as _issue_token

REPO_ROOT = Path(__file__).resolve().parent.parent
TOKEN = "secret-token-that-must-stay-private"
BOT_TOKEN = "123456:bot-secret-that-must-stay-private"

pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="bash not installed")


def _stub(bin_dir: Path, name: str, body: str) -> None:
    bin_dir.mkdir(parents=True, exist_ok=True)
    path = bin_dir / name
    path.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
    path.chmod(0o755)


def _spy_curl(bin_dir: Path, log: Path, answer: str) -> None:
    """A curl that sends nothing: it records its arguments and its stdin."""
    _stub(
        bin_dir,
        "curl",
        f"printf '%s\\n' \"$@\" >> '{log}/argv'\n"
        f"case \" $* \" in *' @- '*|*' -K - '*) cat >> '{log}/stdin' ;; esac\n"
        f"printf '%b' '{answer}'",
    )


def _run(
    script: list[str], env: dict[str, str], bin_dir: Path, stdin: str = ""
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", "-c", 'umask 022; exec bash "$@"', "bash", *script],
        env={"PATH": f"{bin_dir}:{os.environ['PATH']}", **env},
        input=stdin, capture_output=True, encoding="utf-8", timeout=90,
    )


def test_hook_keeps_the_token_out_of_process_arguments(tmp_path: Path) -> None:
    home = tmp_path / "inbox"
    (home / ".claude").mkdir(parents=True)
    (home / ".claude" / ".mcp.json").write_text(
        '{"mcpServers": {"gbrain-memory": {"url": "http://x/memory/mcp",'
        f' "headers": {{"Authorization": "Bearer {TOKEN}"}}}}}}}}',
        encoding="utf-8",
    )
    _spy_curl(tmp_path / "bin", tmp_path, 'data: {"result": {"isError": false}}')

    done = _run(
        [str(REPO_ROOT / "inbox-agent/hooks/save-to-raw.sh"), "мысль", "", "telegram"],
        {"INBOX_AGENT_HOME": str(home)}, tmp_path / "bin",
    )

    assert done.returncode == 0 and done.stdout == "", done.stdout + done.stderr
    assert TOKEN not in (tmp_path / "argv").read_text(encoding="utf-8")
    assert f"Authorization: Bearer {TOKEN}" in (tmp_path / "stdin").read_text(encoding="utf-8")


def test_digest_keeps_the_bot_token_out_of_process_arguments(tmp_path: Path) -> None:
    home = tmp_path / "inbox"
    (home / "secrets").mkdir(parents=True)
    (home / "compiled").mkdir()
    (home / "secrets" / "telegram-bot-token").write_text(BOT_TOKEN, encoding="utf-8")
    _spy_curl(tmp_path / "bin", tmp_path, "ok")
    _stub(tmp_path / "bin", "claude", "echo digest")

    for notes in (0, 1):  # the heartbeat message, then a real digest
        if notes:
            (home / "compiled" / "note.md").write_text("note\n", encoding="utf-8")
        done = _run(
            [str(REPO_ROOT / "inbox-agent/scripts/daily-digest.sh")],
            {"INBOX_AGENT_HOME": str(home), "PRINCE_CHAT_ID": "42",
             "CLAUDE_BIN": str(tmp_path / "bin" / "claude")},
            tmp_path / "bin",
        )
        assert done.returncode == 0, done.stderr

    assert BOT_TOKEN not in (tmp_path / "argv").read_text(encoding="utf-8")
    sent = (tmp_path / "stdin").read_text(encoding="utf-8")
    assert sent.count(f'url = "https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"') == 2


def test_session_recall_keeps_the_token_out_of_process_arguments(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    (workspace / "core" / "hot").mkdir(parents=True)
    (workspace / "core" / "hot" / "handoff.md").write_text("billing\n", encoding="utf-8")
    _spy_curl(tmp_path / "bin", tmp_path, "data: {}")

    done = _run(
        [str(REPO_ROOT / "agent-template/scripts/gbrain-recall-on-start.sh")],
        {"HOME": str(tmp_path), "AGENT_WORKSPACE": str(workspace), "AGENT_ID": "a",
         "MCP_HOST": "http://x", "AGENT_BEARER": TOKEN},
        tmp_path / "bin",
    )

    assert done.returncode == 0, done.stderr
    assert TOKEN not in (tmp_path / "argv").read_text(encoding="utf-8")
    assert f"Authorization: Bearer {TOKEN}" in (tmp_path / "stdin").read_text(encoding="utf-8")


def test_transcription_keeps_the_key_out_of_process_arguments(tmp_path: Path) -> None:
    voice = tmp_path / "voice.ogg"
    voice.write_bytes(b"x")
    _spy_curl(tmp_path / "bin", tmp_path, "text\\n200")

    done = _run(
        [str(REPO_ROOT / "skills/groq-voice/transcribe.sh"), str(voice)],
        {"HOME": str(tmp_path), "GROQ_API_KEY": TOKEN}, tmp_path / "bin",
    )

    assert done.returncode == 0, done.stdout + done.stderr
    assert TOKEN not in (tmp_path / "argv").read_text(encoding="utf-8")


def test_workspace_installer_keeps_the_token_private(tmp_path: Path) -> None:
    home, bin_dir = tmp_path / "home", tmp_path / "bin"
    home.mkdir()
    # Every program the script starts with the token would show it to all users.
    _stub(bin_dir, "sed", f"printf '%s\\n' \"$@\" >> '{tmp_path}/argv'\nexec {shutil.which('sed')} \"$@\"")
    answers = [""] * 15 + [TOKEN, "", "y", "n"]

    done = _run(
        [str(REPO_ROOT / "agent-template/install.sh")],
        {"HOME": str(home)}, bin_dir, "\n".join(answers) + "\n",
    )

    assert done.returncode == 0, done.stdout + done.stderr
    workspace = home / ".claude-lab" / "myagent" / ".claude"
    for name in (".mcp.json", "agent.env"):
        assert TOKEN in (workspace / name).read_text(encoding="utf-8"), name
        assert stat.S_IMODE((workspace / name).stat().st_mode) == 0o600, name
    assert TOKEN not in (tmp_path / "argv").read_text(encoding="utf-8")


FAKE_PYTHON = """
if [ "$1" = -m ] && [ "$2" = venv ]; then
  mkdir -p "$3/bin"
  cp "$FAKE_VENV/python" "$FAKE_VENV/pip" "$3/bin/"
  exit 0
fi
exit 1
"""


def _install_local(
    tmp_path: Path, stdin: str = "n\n", **env: str
) -> tuple[subprocess.CompletedProcess[str], Path]:
    home = Path(env.get("INBOX_AGENT_HOME", tmp_path / "inbox"))
    bin_dir, venv = tmp_path / "bin", tmp_path / "fake-venv"
    _stub(bin_dir, "python3", FAKE_PYTHON)
    _stub(venv, "pip", f"echo \"$*\" >> '{tmp_path}/pip'")
    _stub(venv, "python", f"echo \"$*\" >> '{tmp_path}/started'")
    # What the mode of each file was before anything tightened it.
    _stub(
        bin_dir, "chmod",
        f"[ -f \"$2\" ] && echo \"$(stat -c %a \"$2\") $2\" >> '{tmp_path}/modes'\n"
        f"exec {shutil.which('chmod')} \"$@\"",
    )
    done = _run(
        [str(REPO_ROOT / "scripts/install-local.sh")],
        {"HOME": str(tmp_path), "INBOX_AGENT_HOME": str(home), "FAKE_VENV": str(venv),
         "MCP_HOST": "http://127.0.0.1:8765", "INBOX_BEARER": TOKEN,
         "TELEGRAM_BOT_TOKEN": BOT_TOKEN, "PRINCE_CHAT_ID": "4242", **env},
        bin_dir, stdin,
    )
    return done, home


SECRET_FILES = (".claude/.mcp.json", "secrets/telegram-bot-token", ".env")


def test_local_secret_files_are_private_from_the_start(tmp_path: Path) -> None:
    done, home = _install_local(tmp_path)

    assert done.returncode == 0, done.stderr
    for name in SECRET_FILES:
        assert stat.S_IMODE((home / name).stat().st_mode) == 0o600, name
    modes = (tmp_path / "modes").read_text(encoding="utf-8").splitlines()
    loose = [m for m in modes if not m.startswith("600 ") and m.endswith(
        ("/.mcp.json", "/telegram-bot-token", "/.env"))]
    assert loose == []


def test_local_install_makes_the_venv_the_guides_use(tmp_path: Path) -> None:
    done, home = _install_local(tmp_path)

    assert done.returncode == 0, done.stderr
    assert (home / ".venv" / "bin" / "python").exists()
    assert f"install -r {REPO_ROOT}/inbox-agent/requirements.txt" in (tmp_path / "pip").read_text(encoding="utf-8")


def test_local_install_repeated_keeps_one_allowlist_line(tmp_path: Path) -> None:
    _install_local(tmp_path)
    (tmp_path / "inbox" / ".env").write_text("MY_KEY=1\nPRINCE_CHAT_ID=1\n", encoding="utf-8")

    done, home = _install_local(tmp_path)

    assert done.returncode == 0, done.stderr
    lines = (home / ".env").read_text(encoding="utf-8").splitlines()
    assert lines == ["MY_KEY=1", "PRINCE_CHAT_ID=4242"]


def test_local_install_rejects_a_user_name_as_id(tmp_path: Path) -> None:
    done, _ = _install_local(tmp_path, PRINCE_CHAT_ID="@myname")

    assert done.returncode != 0
    assert "PRINCE_CHAT_ID" in done.stderr


@pytest.mark.parametrize("guide", ["AGENT.md", "docs/setup.md"])
def test_documented_bot_launch_works_after_the_installer(tmp_path: Path, guide: str) -> None:
    # Where the guides' own INBOX_AGENT_HOME points.
    done, home = _install_local(
        tmp_path, INBOX_AGENT_HOME=str(tmp_path / ".claude-lab" / "inbox-agent")
    )
    assert done.returncode == 0, done.stderr
    text = (REPO_ROOT / guide).read_text(encoding="utf-8")
    end = text.index('bot.log" 2>&1 &')
    start = text.rindex("```bash\n", 0, end) + len("```bash\n")
    block = text[start : text.index("```", end)]

    launched = subprocess.run(
        ["bash", "-c", "set -e\n" + block + "\nwait"],
        env={"PATH": os.environ["PATH"], "HOME": str(tmp_path)},
        capture_output=True, encoding="utf-8", timeout=60,
    )

    assert launched.returncode == 0, launched.stderr
    log = (home / "logs" / "bot.log").read_text(encoding="utf-8")
    assert f"{home}/bot.py" in (tmp_path / "started").read_text(encoding="utf-8"), log


def _bot_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content: str | None) -> None:
    if content is not None:
        (tmp_path / ".env").write_text(content, encoding="utf-8")
    # Set first, so that whatever bot.py adds is removed after the test.
    monkeypatch.setenv("PRINCE_CHAT_ID", "")
    monkeypatch.delenv("PRINCE_CHAT_ID")


def _import_bot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> object:
    """bot.py as systemd or a new shell starts it: nothing exported."""
    real = monkeypatch.setenv

    def without_allowlist(name: str, value: str, *args: object) -> None:
        if name != "PRINCE_CHAT_ID":
            real(name, value)

    monkeypatch.setattr(monkeypatch, "setenv", without_allowlist)
    return _load_bot(monkeypatch, tmp_path)


def test_bot_reads_the_saved_allowlist(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _bot_env(tmp_path, monkeypatch, "# mine\nPRINCE_CHAT_ID=4242\n")

    bot = _import_bot(tmp_path, monkeypatch)

    assert bot.ALLOWLIST == {4242}
    assert not bot._allowed(7)


@pytest.mark.parametrize(
    "content",
    [None, "PRINCE_CHAT_ID=\n", "PRINCE_CHAT_ID=@myname\n"],
    ids=["no-file", "empty", "not-a-number"],
)
def test_bot_does_not_start_open_to_everyone_by_accident(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content: str | None
) -> None:
    _bot_env(tmp_path, monkeypatch, content)

    with pytest.raises(SystemExit, match="PRINCE_CHAT_ID"):
        _import_bot(tmp_path, monkeypatch)


def test_bot_can_still_be_opened_on_purpose(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _bot_env(tmp_path, monkeypatch, "PRINCE_CHAT_ID=0\n")

    assert _import_bot(tmp_path, monkeypatch).ALLOWLIST == set()


def test_local_install_repeated_keeps_the_working_connection(tmp_path: Path) -> None:
    """The guide says "run it again" to upgrade; nobody has the token at hand."""
    _, home = _install_local(tmp_path)
    before = (home / ".claude" / ".mcp.json").read_text(encoding="utf-8")

    done, _ = _install_local(tmp_path, MCP_HOST="", INBOX_BEARER="")

    assert done.returncode == 0, done.stderr
    assert (home / ".claude" / ".mcp.json").read_text(encoding="utf-8") == before


def test_local_install_writes_no_connection_without_values(tmp_path: Path) -> None:
    done, home = _install_local(tmp_path, "\n\nn\n", MCP_HOST="", INBOX_BEARER="")

    assert done.returncode == 0, done.stderr
    assert not (home / ".claude" / ".mcp.json").exists()
    assert "run this script again" in done.stdout


@pytest.mark.parametrize(
    "line",
    ['PRINCE_CHAT_ID="4242"', "PRINCE_CHAT_ID=4242  # me", "PRINCE_CHAT_ID=4242\r",
     "export PRINCE_CHAT_ID=4242"],
    ids=["quoted", "comment", "windows", "export"],
)
def test_local_install_accepts_what_the_bot_accepts(tmp_path: Path, line: str) -> None:
    home = tmp_path / "inbox"
    home.mkdir()
    (home / ".env").write_bytes(f"{line}\n".encode())

    done, _ = _install_local(tmp_path, PRINCE_CHAT_ID="")

    assert done.returncode == 0, done.stderr
    assert (home / ".env").read_text(encoding="utf-8").splitlines() == ["PRINCE_CHAT_ID=4242"]


def test_local_install_replaces_the_env_file_by_rename(tmp_path: Path) -> None:
    home = tmp_path / "inbox"
    home.mkdir()
    (home / ".env").write_text("MY_KEY=1\n", encoding="utf-8")
    # A second name for the file as it was: writing in place would change it.
    os.link(home / ".env", tmp_path / "old-env")

    done, _ = _install_local(tmp_path)

    assert done.returncode == 0, done.stderr
    assert (tmp_path / "old-env").read_text(encoding="utf-8") == "MY_KEY=1\n"
    assert (home / ".env").read_text(encoding="utf-8") == "MY_KEY=1\nPRINCE_CHAT_ID=4242\n"
    assert stat.S_IMODE((home / ".env").stat().st_mode) == 0o600
    assert list(home.glob(".env.*")) == []


CRONTAB_STUB = """
if [ "$1" = -l ]; then cat "$CRON_STATE" 2>/dev/null; exit 0; fi
# "-" is stdin. Written aside first: `crontab -l` may still be reading.
if [ "$1" = - ]; then cat > "$CRON_STATE.new"; else cp "$1" "$CRON_STATE.new"; fi
mv "$CRON_STATE.new" "$CRON_STATE"
"""


def test_local_install_fills_the_telegram_id_into_the_crontab(tmp_path: Path) -> None:
    _stub(tmp_path / "bin", "crontab", CRONTAB_STUB)

    done, home = _install_local(tmp_path, stdin="y\n", CRON_STATE=str(tmp_path / "crontab"))

    assert done.returncode == 0, done.stderr
    installed = (tmp_path / "crontab").read_text(encoding="utf-8")
    assert "PRINCE_CHAT_ID=4242 " in installed and "YOUR_TG_USER_ID" not in installed
    # Step 9 of the guides installs this same file.
    copy = (home / "scripts" / "crontab.example").read_text(encoding="utf-8")
    assert "PRINCE_CHAT_ID=4242 " in copy and "YOUR_TG_USER_ID" not in copy


def test_local_install_without_an_id_installs_no_crontab(tmp_path: Path) -> None:
    _stub(tmp_path / "bin", "crontab", CRONTAB_STUB)

    done, _ = _install_local(
        tmp_path, stdin="\ny\n", PRINCE_CHAT_ID="", CRON_STATE=str(tmp_path / "crontab")
    )

    assert done.returncode == 0, done.stderr
    assert not (tmp_path / "crontab").exists()
    assert "crontab not installed" in done.stdout


def test_shell_reads_the_crontab_placeholder_as_a_value(tmp_path: Path) -> None:
    """<...> was a redirection: cron created stray files and ran without the id."""
    template = (REPO_ROOT / "inbox-agent/scripts/crontab.example").read_text(encoding="utf-8")
    line = next(x for x in template.splitlines() if "daily-digest.sh" in x and x[:1] != "#")
    command = line.split(maxsplit=5)[5]
    _stub(tmp_path / "bin", "bash", 'printf "%s" "$PRINCE_CHAT_ID"')
    logs = tmp_path / ".claude-lab" / "inbox-agent" / "logs"
    logs.mkdir(parents=True)

    done = subprocess.run(
        ["/bin/sh", "-c", command], cwd=tmp_path, capture_output=True, text=True, timeout=30,
        env={"PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}", "HOME": str(tmp_path)},
    )

    assert done.returncode == 0, done.stderr
    assert "YOUR_TG_USER_ID" in (logs / "daily-digest.log").read_text(encoding="utf-8")


@pytest.mark.parametrize("guide", ["AGENT.md", "docs/setup.md"])
@pytest.mark.parametrize("filled", [False, True], ids=["placeholder", "filled"])
def test_documented_crontab_step(tmp_path: Path, guide: str, filled: bool) -> None:
    text = (REPO_ROOT / guide).read_text(encoding="utf-8")
    heading = "### Step 9" if guide == "AGENT.md" else "## Step 9"
    start = text.index("```bash\n", text.index(heading)) + len("```bash\n")
    block = text[start : text.index("```", start)]
    scripts = tmp_path / ".claude-lab" / "inbox-agent" / "scripts"
    scripts.mkdir(parents=True)
    template = (REPO_ROOT / "inbox-agent/scripts/crontab.example").read_text(encoding="utf-8")
    if filled:
        template = template.replace("__YOUR_TG_USER_ID__", "4242")
    (scripts / "crontab.example").write_text(template, encoding="utf-8")
    _stub(tmp_path / "bin", "crontab", CRONTAB_STUB)
    (tmp_path / "crontab").write_text("# mine\n", encoding="utf-8")

    done = subprocess.run(
        ["bash", "-c", block], cwd=tmp_path, capture_output=True, text=True, timeout=30,
        env={"PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}", "HOME": str(tmp_path),
             "CRON_STATE": str(tmp_path / "crontab")},
    )

    installed = (tmp_path / "crontab").read_text(encoding="utf-8")
    assert installed.startswith("# mine\n"), "the existing crontab was lost"
    assert ("PRINCE_CHAT_ID=4242 " in installed) is filled
    assert ("STOP" in done.stdout) is not filled


def test_recall_only_command_of_step_14_is_accepted(monkeypatch: pytest.MonkeyPatch) -> None:
    """--scopes '' on its own is refused; the step has to give the read scopes too."""
    text = (REPO_ROOT / "AGENT.md").read_text(encoding="utf-8")
    step = text[text.index("### Step 14") : text.index("### Step 15")]
    commands = [x for x in step.splitlines() if "issue-agent-token.py" in x]
    assert commands
    for command in commands:
        # A researcher-agent, as section 5.2 describes it.
        filled = command.replace("<write-scopes>", "").replace("<read-scopes>", "*")
        argv = shlex.split(shlex.split(filled)[-1].split("issue-agent-token.py", 1)[1])
        code, issued = _issue_token(monkeypatch, argv)
        assert code == 0, command
        assert issued == [([], ["*"])], command


@pytest.mark.parametrize("earlier", ["1111", "<YOUR_TG_USER_ID>"], ids=["wrong-id", "old-placeholder"])
def test_local_install_replaces_an_earlier_digest_line(tmp_path: Path, earlier: str) -> None:
    _stub(tmp_path / "bin", "crontab", CRONTAB_STUB)
    state = str(tmp_path / "crontab")
    _install_local(tmp_path, stdin="y\n", CRON_STATE=state)
    # As an earlier run left both: another id, or the placeholder itself.
    for path in (tmp_path / "crontab", tmp_path / "inbox" / "scripts" / "crontab.example"):
        text = path.read_text(encoding="utf-8").replace("PRINCE_CHAT_ID=4242", f"PRINCE_CHAT_ID={earlier}")
        path.write_text(f"# mine\n{text}" if path.name == "crontab" else text, encoding="utf-8")

    done, _ = _install_local(tmp_path, stdin="y\n", CRON_STATE=state)

    assert done.returncode == 0, done.stderr
    lines = (tmp_path / "crontab").read_text(encoding="utf-8").splitlines()
    assert "# mine" in lines
    for script in ("compile.sh", "daily-digest.sh"):
        assert len([x for x in lines if script in x]) == 1, lines
    assert "PRINCE_CHAT_ID=4242 " in "\n".join(lines)


def test_local_install_writes_through_a_linked_env_file(tmp_path: Path) -> None:
    home, kept = tmp_path / "inbox", tmp_path / "dotfiles"
    home.mkdir()
    kept.mkdir()
    (kept / "inbox.env").write_text("MY_KEY=1\n", encoding="utf-8")
    (home / ".env").symlink_to("../dotfiles/inbox.env")

    done, _ = _install_local(tmp_path)

    assert done.returncode == 0, done.stderr
    assert (home / ".env").is_symlink()
    assert (kept / "inbox.env").read_text(encoding="utf-8") == "MY_KEY=1\nPRINCE_CHAT_ID=4242\n"
