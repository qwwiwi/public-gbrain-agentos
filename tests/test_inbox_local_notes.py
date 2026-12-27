"""The inbox-agent's own files: no forward overwrites another, and the bot
passes the hook's warning on to the user."""
from __future__ import annotations

import asyncio
import importlib.util
import os
import subprocess
import sys
import types
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
HOOK = REPO_ROOT / "inbox-agent" / "hooks" / "save-to-raw.sh"
COMPILE = REPO_ROOT / "inbox-agent" / "scripts" / "compile.sh"
BOT = REPO_ROOT / "inbox-agent" / "bot.py"

# Every call of `date` answers with the same second.
FROZEN_DATE = """#!/bin/sh
case "$*" in
    *%s*) echo 1700000000 ;;
    *%FT*) echo 2026-05-05T10:00:00Z ;;
    *%Y-%m-%d*) echo 2026-05-05 ;;
    *) echo 2026-05 ;;
esac
"""


def _executable(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    path.chmod(0o755)
    return path


def _hook(tmp_path: Path, text: str) -> subprocess.Popen[str]:
    """Start the hook with no .mcp.json: only the local copy is written."""
    _executable(tmp_path / "bin" / "date", FROZEN_DATE)
    return subprocess.Popen(
        ["bash", str(HOOK), text, "", "telegram"],
        env={
            "PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}",
            "INBOX_AGENT_HOME": str(tmp_path / "inbox"),
        },
        stdout=subprocess.PIPE,
        encoding="utf-8",
    )


def _forward(tmp_path: Path, *texts: str, parallel: bool = False) -> list[str]:
    processes = []
    for text in texts:
        processes.append(_hook(tmp_path, text))
        if not parallel:
            processes[-1].wait(timeout=30)
    for process in processes:
        process.communicate(timeout=30)
        assert process.returncode == 0
    raw = tmp_path / "inbox" / "raw"
    return [f.read_text(encoding="utf-8") for f in sorted(raw.rglob("*.md"))]


@pytest.mark.parametrize("parallel", [False, True], ids=["in-turn", "parallel"])
@pytest.mark.parametrize(
    ("first", "second"),
    [
        # Cyrillic drops out of the slug, so both URLs get one name.
        ("https://example.com/Москва", "https://example.com/Казань"),
        ("https://example.com/a первое мнение", "https://example.com/a второе мнение"),
        ("мысль в ту же секунду", "другая мысль в ту же секунду"),
    ],
    ids=["cyrillic-urls", "same-url", "same-second-texts"],
)
def test_two_forwards_keep_both_local_copies(
    tmp_path: Path, first: str, second: str, parallel: bool
) -> None:
    notes = _forward(tmp_path, first, second, parallel=parallel)

    assert len(notes) == 2
    assert any(first in n for n in notes) and any(second in n for n in notes)


def test_repeated_forward_keeps_one_local_copy(tmp_path: Path) -> None:
    link = "https://example.com/a"

    assert len(_forward(tmp_path, link, link)) == 1


def test_compile_keeps_notes_that_share_a_name(tmp_path: Path) -> None:
    home = tmp_path / "inbox"
    for month, body in [("2026-04", "апрельская"), ("2026-05", "майская")]:
        raw = home / "raw" / month / "web" / "example-com-a.md"
        raw.parent.mkdir(parents=True)
        raw.write_text(
            f"---\nsource: text\ntype: web\ntags: [web]\ncompiled: false\n---\n\n{body}\n",
            encoding="utf-8",
        )
    claude = _executable(tmp_path / "claude", "#!/bin/sh\ncat >/dev/null\necho summary\n")

    subprocess.run(
        ["bash", str(COMPILE)],
        env={
            "PATH": os.environ["PATH"],
            "INBOX_AGENT_HOME": str(home),
            "CLAUDE_BIN": str(claude),
        },
        check=True,
        timeout=60,
    )

    compiled = [f.read_text(encoding="utf-8") for f in (home / "compiled").rglob("*.md")]
    assert len(compiled) == 2
    assert any("апрельская" in c for c in compiled)
    assert any("майская" in c for c in compiled)


def _load_bot(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Any:
    """Import bot.py without python-telegram-bot installed."""
    telegram = types.ModuleType("telegram")
    telegram.Update = object
    constants = types.ModuleType("telegram.constants")
    constants.ParseMode = MagicMock()
    ext = types.ModuleType("telegram.ext")
    for name in ("Application", "CommandHandler", "MessageHandler", "filters"):
        setattr(ext, name, MagicMock())
    ext.ContextTypes = MagicMock()
    for module in (telegram, constants, ext):
        monkeypatch.setitem(sys.modules, module.__name__, module)
    monkeypatch.setenv("INBOX_AGENT_HOME", str(tmp_path))
    monkeypatch.setenv("PRINCE_CHAT_ID", "0")
    spec = importlib.util.spec_from_file_location("inbox_bot", BOT)
    assert spec and spec.loader
    bot = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(bot)
    return bot


@pytest.mark.parametrize(
    ("rc", "hook_says", "reply_has"),
    [
        (0, "Заметка не сохранена.", "Заметка не сохранена."),
        (1, "Заметка не сохранена: диск.", "Заметка не сохранена: диск."),
        (0, "", "Saved to knowledge base"),
    ],
    ids=["shared-memory-failed", "local-write-failed", "saved"],
)
def test_bot_reply_follows_the_hook(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    rc: int,
    hook_says: str,
    reply_has: str,
) -> None:
    bot = _load_bot(monkeypatch, tmp_path)
    monkeypatch.setattr(bot, "_run_hook", AsyncMock(return_value=(rc, hook_says, "")))
    ack = MagicMock(edit_text=AsyncMock())
    message = MagicMock(text="мысль", reply_text=AsyncMock(return_value=ack))

    asyncio.run(bot.on_message(MagicMock(effective_message=message), None))

    assert reply_has in ack.edit_text.await_args.args[0]


def test_link_without_latin_letters_gets_a_name(tmp_path: Path) -> None:
    _forward(tmp_path, "https://пример.рф", "https://сайт.рф")

    names = [f.name for f in (tmp_path / "inbox" / "raw").rglob("*.md")]
    assert len(names) == 2
    assert all(n.startswith("link-") for n in names), names
