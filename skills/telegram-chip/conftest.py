"""The telegram-chip tests are optional: they need telethon.

The core suite does not depend on it, so without telethon every test module of
this skill is reported as skipped instead of failing to import.
"""
from __future__ import annotations

import importlib.util
from collections.abc import Iterator
from pathlib import Path

import pytest

REASON = "optional telegram-chip tests: telethon is not installed"


class _SkippedModule(pytest.Module):
    """A test module that is reported, but never imported."""

    def collect(self) -> Iterator[pytest.Item]:
        pytest.skip(REASON, allow_module_level=True)


def pytest_pycollect_makemodule(module_path: Path, parent: pytest.Collector) -> pytest.Module | None:
    """Replace this folder's test modules when telethon is missing."""
    if importlib.util.find_spec("telethon") is None:
        return _SkippedModule.from_parent(parent, path=module_path)
    return None
