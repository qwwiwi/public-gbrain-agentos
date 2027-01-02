"""Shared pytest fixtures and marks for gbrain tests.

Integration tests that need a live Postgres / FastEmbed model are marked
with `@pytest.mark.integration` and skipped by default unless the env var
GBRAIN_TEST_INTEGRATION=1 is set.
"""
import os
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from pathlib import Path

import pytest

# Make sibling `services` package importable regardless of cwd.
_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))


def pytest_configure(config: pytest.Config) -> None:
    """Register custom marks."""
    config.addinivalue_line(
        "markers",
        "integration: requires a running Postgres + FastEmbed environment",
    )


def pytest_collection_modifyitems(
    config: pytest.Config, items: list[pytest.Item]
) -> None:
    """Skip integration tests unless GBRAIN_TEST_INTEGRATION=1."""
    if os.environ.get("GBRAIN_TEST_INTEGRATION") == "1":
        return
    skip_integration = pytest.mark.skip(
        reason="integration test (set GBRAIN_TEST_INTEGRATION=1 to enable)"
    )
    for item in items:
        if "integration" in item.keywords:
            item.add_marker(skip_integration)


def _postgres_bin() -> Path | None:
    """The folder with initdb and pg_ctl; Debian keeps them out of PATH."""
    found = shutil.which("initdb")
    candidates = [Path(found).parent] if found else []
    candidates += sorted(Path("/usr/lib/postgresql").glob("*/bin"), reverse=True)
    return next((p for p in candidates if (p / "initdb").exists() and (p / "pg_ctl").exists()), None)


@pytest.fixture(scope="session")
def postgres() -> Iterator[dict[str, str]]:
    """A private empty Postgres for the tests that need real SQL.

    Yields the ``PG*`` variables that reach it and a ``PATH`` with its programs. It listens on a socket in a
    temporary folder only and is removed afterwards. Skipped where Postgres is
    not installed or may not run (it refuses to start as root).
    """
    binaries = _postgres_bin()
    if binaries is None or os.geteuid() == 0:
        pytest.skip("Postgres is not installed, or the tests run as root")
    # Not tmp_path: the path of a socket is limited to 107 characters.
    with tempfile.TemporaryDirectory(prefix="pg") as folder:
        subprocess.run(
            [binaries / "initdb", "-D", f"{folder}/data", "-U", "postgres", "-A", "trust",
             "--no-sync", "-E", "UTF8", "--locale=C"],
            check=True, capture_output=True, timeout=60,
        )
        server = [binaries / "pg_ctl", "-D", f"{folder}/data", "-w", "-l", f"{folder}/log"]
        subprocess.run(
            [*server, "-o", f"-c listen_addresses='' -c fsync=off -k {folder}", "start"],
            check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60,
        )
        try:
            yield {
                "PGHOST": folder, "PGUSER": "postgres", "PGDATABASE": "postgres",
                "PATH": f"{binaries}:{os.environ['PATH']}",
            }
        finally:
            subprocess.run([*server, "-m", "immediate", "stop"], capture_output=True, timeout=60)
