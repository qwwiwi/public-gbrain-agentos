"""scripts/sanitize-check.sh: generic patterns in the repo, private names outside it.

Forbidden-looking samples are assembled at run time so that this file itself
passes the check.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / "scripts" / "sanitize-check.sh"
LIST_VAR = "SANITIZE_PRIVATE_LIST"
LIST_FILE = ".sanitize-private"
PRIVATE_NAME = "quokka-build-host"


def _tree(tmp_path: Path, text: str) -> Path:
    """A small checkout holding the script and one document."""
    root = tmp_path / "checkout"
    (root / "scripts").mkdir(parents=True)
    (root / "docs").mkdir()
    shutil.copy(SCRIPT, root / "scripts" / SCRIPT.name)
    (root / "docs" / "note.md").write_text(text + "\n", encoding="utf-8")
    return root


def _check(root: Path, **env: str) -> subprocess.CompletedProcess[str]:
    base = {k: v for k, v in os.environ.items() if k != LIST_VAR}
    return subprocess.run(
        ["bash", str(root / "scripts" / SCRIPT.name)],
        env={**base, **env},
        capture_output=True,
        text=True,
        timeout=60,
    )


def test_repository_holds_no_literal_inventory() -> None:
    text = SCRIPT.read_text(encoding="utf-8")

    assert "FORBIDDEN=" not in text
    assert not re.search(r"(?<![0-9.])(\d{1,3}\\?\.){3}\d{1,3}", text)
    assert not re.search(r"@[A-Za-z]{4,}", text)


def test_missing_private_list_is_said_out_loud(tmp_path: Path) -> None:
    result = _check(_tree(tmp_path, f"deploy to {PRIVATE_NAME}"))

    assert result.returncode == 0, result.stderr
    assert "private list NOT checked" in result.stdout


def test_untracked_private_list_is_used(tmp_path: Path) -> None:
    root = _tree(tmp_path, f"deploy to {PRIVATE_NAME.upper()}")
    (root / LIST_FILE).write_text(
        f"# our hosts\n\n{PRIVATE_NAME}\r\n", encoding="utf-8"
    )

    result = _check(root)

    assert result.returncode == 1
    assert "docs/note.md:1" in result.stderr


def test_private_list_from_the_environment(tmp_path: Path) -> None:
    listing = tmp_path / "private.txt"
    listing.write_text(f"{PRIVATE_NAME}\n", encoding="utf-8")

    result = _check(_tree(tmp_path, PRIVATE_NAME), **{LIST_VAR: str(listing)})

    assert result.returncode == 1


def test_clean_tree_passes_with_a_private_list(tmp_path: Path) -> None:
    root = _tree(tmp_path, "nothing special here")
    (root / LIST_FILE).write_text(f"{PRIVATE_NAME}\n", encoding="utf-8")

    result = _check(root)

    assert result.returncode == 0, result.stderr
    assert "NOT checked" not in result.stdout


@pytest.mark.parametrize("content", [None, "broken(\n"], ids=["no-file", "bad-regex"])
def test_unusable_private_list_is_not_a_pass(
    tmp_path: Path, content: str | None
) -> None:
    listing = tmp_path / "private.txt"
    if content is not None:
        listing.write_text(content, encoding="utf-8")

    result = _check(_tree(tmp_path, "clean"), **{LIST_VAR: str(listing)})

    assert result.returncode == 2
    assert "OK" not in result.stdout


@pytest.mark.parametrize(
    "text",
    [
        "host 10." + "1.2.3",
        "http://192." + "168.1.20:8080/x",
        "ssh root@100." + "101.5.9",
        "172." + "16.4.4.",
        "cd /home/" + "jsmith/project",
        "open /Users/" + "jsmith/file",
        "token ghp_" + "a" * 36,
        "-----BEGIN OPENSSH " + "PRIVATE KEY-----",
    ],
    ids=["ten", "lan", "tailnet", "docker", "home", "mac-home", "token", "key"],
)
def test_generic_patterns(tmp_path: Path, text: str) -> None:
    result = _check(_tree(tmp_path, text))

    assert result.returncode == 1, result.stdout
    assert "docs/note.md" in result.stderr


@pytest.mark.parametrize(
    "text",
    [
        "Tailscale uses 100.64.0.0/10 addresses",
        "curl http://127.0.0.1:8765/ and 8.8.8.8",
        "WorkingDirectory=/home/YOUR_USER/app and /Users/you/app",
        "cd /home/$USER and /home/<name>",
    ],
    ids=["cidr", "loopback", "placeholder", "variable"],
)
def test_ordinary_documentation_passes(tmp_path: Path, text: str) -> None:
    result = _check(_tree(tmp_path, text))

    assert result.returncode == 0, result.stderr


def test_local_secrets_are_not_scanned(tmp_path: Path) -> None:
    root = _tree(tmp_path, "clean")
    (root / ".env").write_text("PG_HOST=10." + "0.0.9\n", encoding="utf-8")

    assert _check(root).returncode == 0


def test_private_list_is_ignored_by_git() -> None:
    lines = (REPO_ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()

    assert LIST_FILE in lines
