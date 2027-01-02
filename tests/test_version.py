"""One version number: the file VERSION, and everything that repeats it."""
from __future__ import annotations

import re
import subprocess
import tomllib
from pathlib import Path

from tests.test_install_services import _run
from tests.test_install_without_domain import INSTALL, REPO_ROOT, _section


def _version() -> str:
    return (REPO_ROOT / "VERSION").read_text(encoding="utf-8").strip()


def test_version_file_holds_one_semantic_version() -> None:
    assert re.fullmatch(r"\d+\.\d+\.\d+", _version())


def test_package_takes_its_version_from_the_file() -> None:
    config = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert "version" not in config["project"]
    assert config["project"]["dynamic"] == ["version"]
    assert config["tool"]["setuptools"]["dynamic"]["version"] == {"file": ["VERSION"]}


def test_changelog_starts_with_unreleased_then_this_version() -> None:
    changelog = (REPO_ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    headings = re.findall(r"^## (.+)$", changelog, flags=re.MULTILINE)
    assert headings[0] == "[Unreleased]"
    assert re.fullmatch(rf"\[{re.escape(_version())}\] - \d{{4}}-\d{{2}}-\d{{2}}", headings[1])
    # Each heading is a link; without its address it shows brackets.
    for heading in headings:
        assert f"\n{heading.split(' ')[0]}: https://" in changelog


def _installer(install_dir: Path, checkout: Path) -> subprocess.CompletedProcess[str]:
    """Step 2, where the version is announced, and the final message."""
    done = _run(
        f"REPO_ROOT='{checkout}' INSTALL_DIR='{install_dir}' ETC_DIR='{install_dir}/etc'\n"
        # What /etc/os-release leaves in the shell.
        "VERSION='24.04 LTS (Noble Numbat)'\n"
        "ADMIN_TOKEN_FILE=/nowhere\n"
        + _section("2. Loading .env", "3. apt packages")
        + INSTALL[INSTALL.index('note "16. done"') :]
    )
    assert done.returncode == 0, done.stderr
    return done


def test_installer_shows_the_new_and_the_installed_version(tmp_path: Path) -> None:
    installed, checkout = tmp_path / "opt", tmp_path / "clone"
    for folder, version in ((installed, "0.1.9"), (checkout, "7.8.9")):
        folder.mkdir()
        (folder / "VERSION").write_text(f"{version}\n", encoding="utf-8")

    out = _installer(installed, checkout).stdout

    assert "gbrain 7.8.9 (on this server now: 0.1.9)" in out
    assert re.search(rf"^Version: +7\.8\.9 \(cat {re.escape(str(installed))}/VERSION\)$", out, re.M)


def test_installer_works_on_a_server_from_before_versions(tmp_path: Path) -> None:
    (tmp_path / "opt").mkdir()

    out = _installer(tmp_path / "opt", REPO_ROOT).stdout

    assert f"gbrain {_version()} (on this server now: none, or older than 0.2.0)" in out
