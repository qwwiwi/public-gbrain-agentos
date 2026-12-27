"""Render caddy/Caddyfile.template the way scripts/install.sh does.

``caddy validate`` runs too when a binary is found: ``CADDY_BIN`` or ``caddy``
on PATH.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
TEMPLATE = REPO_ROOT / "caddy" / "Caddyfile.template"
CADDY_BIN = os.environ.get("CADDY_BIN") or shutil.which("caddy")

pytestmark = pytest.mark.skipif(
    shutil.which("envsubst") is None, reason="envsubst (gettext) not installed"
)


def _render() -> str:
    """Return the rendered config without comment lines."""
    result = subprocess.run(
        ["envsubst"],
        input=TEMPLATE.read_text(encoding="utf-8"),
        # DOMAIN is the full host name, as AGENT.md and docs/setup.md use it.
        env={"DOMAIN": "mcp.example.com", "ACME_EMAIL": "you@example.com"},
        capture_output=True,
        text=True,
        check=True,
    )
    return "\n".join(
        line for line in result.stdout.splitlines()
        if not line.lstrip().startswith("#")
    )


def test_site_address_and_tls_email_are_the_real_values() -> None:
    lines = [line.strip() for line in _render().splitlines() if line.strip()]

    assert lines[0] == "mcp.example.com {"
    assert lines[1] == "tls you@example.com"


@pytest.mark.parametrize(
    ("service", "port"),
    [("memory", 8767), ("recall", 8768), ("swarm", 8766), ("task", 8769)],
)
def test_prefix_is_stripped_before_the_service(service: str, port: int) -> None:
    """The services serve ``/mcp``, so ``/<service>`` must not reach them."""
    block = re.search(
        rf"handle_path /{service}/\* \{{\s*reverse_proxy 127\.0\.0\.1:(\d+)",
        _render(),
    )

    assert block is not None, f"no handle_path route for /{service}/*"
    assert int(block.group(1)) == port


@pytest.mark.skipif(CADDY_BIN is None, reason="caddy binary not found")
def test_caddy_validates_the_rendered_config(tmp_path: Path) -> None:
    config = tmp_path / "Caddyfile"
    # The installed log directory is not writable for a test run.
    config.write_text(
        _render().replace("/var/log/caddy/", f"{tmp_path}/") + "\n",
        encoding="utf-8",
    )

    result = subprocess.run(
        [str(CADDY_BIN), "validate", "--config", str(config), "--adapter", "caddyfile"],
        env={"HOME": str(tmp_path), "PATH": os.environ["PATH"]},
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stderr
