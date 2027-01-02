"""Commands in the guides have to work on an installed server.

``psql -U gbrain`` fails there (the local socket uses peer authentication), and
the system Python has none of the packages the server scripts import.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent

BROKEN = {
    "psql as another system user": re.compile(r"(?<!sudo -u )\bpsql\s+-U\s+gbrain\b"),
    "system python for a server script": re.compile(
        r"(?<![/.\w-])python3?\s+(\S*/)?(?<!gbrain-doctor/scripts/)"
        r"(issue-agent-token|issue-hmac-secret|gbrain_doctor|hermes_signed_proxy)\.py"
    ),
    "system python for the Telegram session script": re.compile(
        r"(?<![/.\w-])python3?\s+session_string_generator\.py"
    ),
    # The script and the .env it reads belong to the service user.
    "smoke test as root": re.compile(r"\bsudo\s+(?!-u\s)[^|;&\"]*smoke-test\.sh"),
    "system python for the webhook listener, which needs aiohttp": re.compile(
        r"ExecStart=/usr/bin/python3 \S*webhook_listener|<string>/usr/bin/python3</string>"
    ),
}


@pytest.mark.parametrize("problem", BROKEN)
def test_guides_show_commands_that_work(problem: str) -> None:
    found = [
        f"{path.relative_to(REPO_ROOT)}:{number}"
        for path in sorted(REPO_ROOT.rglob("*.md"))
        if not any(part.startswith(".") for part in path.relative_to(REPO_ROOT).parts)
        # The doctor skill has its own stdlib-only script of the same name.
        and "skills/gbrain-doctor" not in path.as_posix()
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
        if BROKEN[problem].search(line)
    ]

    assert found == []


ROTATION_SECTIONS = {
    "security.md": ("**Rotate", "\n---"),
    "troubleshooting.md": ("**Rotate", "\n---"),
    "setup.md": ("**Rotating tokens.**", "\n**Log rotation.**"),
}


@pytest.mark.parametrize("name", sorted(ROTATION_SECTIONS))
def test_rotation_guide_matches_one_token_per_agent(name: str) -> None:
    """Issuing replaces the only token row, so a later --revoke kills the new one."""
    text = (REPO_ROOT / "docs" / name).read_text(encoding="utf-8")
    start, end = ROTATION_SECTIONS[name]
    begin = text.index(start)
    section = text[begin:text.index(end, begin)]

    assert "stops working at once" in section
    assert "leaves the old one valid" not in section
    assert "without downtime" not in section
    assert not re.search(r"issue-agent-token\.py[^`\n]*--revoke", section)
    assert "then revoke" not in section
