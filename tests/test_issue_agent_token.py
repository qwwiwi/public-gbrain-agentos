"""Scopes of scripts/issue-agent-token.py, and the ones the repo suggests."""
from __future__ import annotations

import importlib.util
import re
import sys
from pathlib import Path
from types import ModuleType

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent

# Files that tell a reader (or an installing agent) which scopes to pass.
SUGGESTING_FILES = [
    REPO_ROOT / "README.md",
    REPO_ROOT / "AGENT.md",
    REPO_ROOT / "scripts" / "install.sh",
    REPO_ROOT / "scripts" / "issue-agent-token.py",
    *sorted((REPO_ROOT / "docs").glob("*.md")),
    *sorted((REPO_ROOT / "agent-template" / "docs").glob("*.md")),
]

# ``--scopes 'a,b'`` / ``--scopes a,b``, with an optional ``--read-scopes`` after.
# A bare word counts only with a comma or '*', so prose like "--scopes or" does not.
_VALUE = r"(?:'([^'\n]*)'|\"([^\"\n]*)\"|([^\s`'\"\\]*[,*][^\s`'\"\\]*))"
_SUGGESTION = re.compile(
    rf"--scopes[ =]{_VALUE}(?:[ \t\\\n]+--read-scopes[ =]{_VALUE})?"
)


def _load_script() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "issue_agent_token", REPO_ROOT / "scripts" / "issue-agent-token.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _run(
    monkeypatch: pytest.MonkeyPatch, args: list[str]
) -> tuple[int, list[tuple[list[str], list[str]]]]:
    """Run the CLI without a database. Return exit code and issued scopes."""
    script = _load_script()
    issued: list[tuple[list[str], list[str]]] = []

    async def fake_issue(agent: str, write: list[str], read: list[str]) -> str:
        issued.append((write, read))
        return "token"

    monkeypatch.setattr(script, "_issue", fake_issue)
    try:
        code = script.main(["--agent", "a", *args])
    except SystemExit as exc:
        code = int(exc.code or 0)
    return code, issued


def _suggestions() -> list[tuple[str, list[str]]]:
    """Every concrete ``--scopes`` command line the repo shows."""
    found: list[tuple[str, list[str]]] = []
    for path in SUGGESTING_FILES:
        text = path.read_text(encoding="utf-8")
        for match in _SUGGESTION.finditer(text):
            scopes = next(g for g in match.groups()[:3] if g is not None)
            # Placeholders such as <write-scopes> or '...' suggest nothing.
            if scopes.startswith("<") or scopes == "...":
                continue
            args = ["--scopes", scopes]
            read = next((g for g in match.groups()[3:] if g is not None), None)
            if read is not None:
                args += ["--read-scopes", read]
            line = text.count("\n", 0, match.start()) + 1
            found.append((f"{path.relative_to(REPO_ROOT)}:{line}", args))
    return found


@pytest.mark.parametrize(
    ("where", "args"), _suggestions(), ids=[w for w, _ in _suggestions()]
)
def test_suggested_scopes_are_accepted(
    monkeypatch: pytest.MonkeyPatch, where: str, args: list[str]
) -> None:
    code, issued = _run(monkeypatch, args)

    assert code == 0, f"{where} suggests {args}"
    assert issued and (issued[0][0] or issued[0][1])


def test_installer_suggests_a_scope_that_can_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    text = (REPO_ROOT / "scripts" / "install.sh").read_text(encoding="utf-8")
    match = _SUGGESTION.search(text, text.index("Next steps:"))

    assert match is not None
    scopes = next(g for g in match.groups()[:3] if g is not None)
    _, issued = _run(monkeypatch, ["--scopes", scopes])
    assert issued and "30-decisions" in issued[0][0]


@pytest.mark.parametrize(
    "args",
    [
        ["--scopes", "read,write"],
        ["--scopes", "30-decisions,50-externl"],
        ["--scopes", "30-decisions", "--read-scopes", "read"],
        ["--scopes", ""],
    ],
    ids=["read-write", "one-typo", "bad-read-scope", "nothing-at-all"],
)
def test_scope_that_grants_nothing_is_refused(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    args: list[str],
) -> None:
    code, issued = _run(monkeypatch, args)

    assert code != 0
    assert issued == []
    # The message must show what would work.
    assert "30-decisions" in capsys.readouterr().err


def test_recall_only_token(monkeypatch: pytest.MonkeyPatch) -> None:
    code, issued = _run(monkeypatch, ["--scopes", "", "--read-scopes", "*"])

    assert code == 0
    assert issued == [([], ["*"])]


@pytest.mark.parametrize("scopes", ["*", "10-tasks", "slots", "swarm", "swarm-all", "90-inbox"])
def test_every_kind_of_scope_is_accepted(
    monkeypatch: pytest.MonkeyPatch, scopes: str
) -> None:
    code, issued = _run(monkeypatch, ["--scopes", scopes])

    assert code == 0
    assert issued == [([scopes], [scopes])]


def test_omitted_read_scopes_default_to_the_write_scopes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    code, issued = _run(monkeypatch, ["--scopes", "30-decisions"])

    assert code == 0
    assert issued == [(["30-decisions"], ["30-decisions"])]


def test_empty_read_scopes_mean_no_read_access(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    code, issued = _run(
        monkeypatch, ["--scopes", "30-decisions", "--read-scopes", ""]
    )

    assert code == 0
    assert issued == [(["30-decisions"], [])]
