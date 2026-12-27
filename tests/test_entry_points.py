"""Every command ``pip install`` creates has to find the function it names."""
from __future__ import annotations

import os
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["scripts"]


@pytest.mark.parametrize("target", SCRIPTS.values(), ids=SCRIPTS.keys())
def test_entry_point_resolves(target: str) -> None:
    module, _, function = target.partition(":")

    done = subprocess.run(
        [sys.executable, "-c", f"from {module} import {function}; assert callable({function})"],
        cwd=REPO_ROOT,
        # The servers read the password at import; an empty one is a set one.
        env={"PATH": os.environ["PATH"], "PG_PASSWORD": "", "PYTHONDONTWRITEBYTECODE": "1"},
        capture_output=True,
        encoding="utf-8",
        timeout=60,
    )

    assert done.returncode == 0, done.stderr[-800:]
