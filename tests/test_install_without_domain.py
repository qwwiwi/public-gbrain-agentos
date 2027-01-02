"""Install and re-install: the no-domain path works, and nothing saved is lost.

Sections of ``scripts/install.sh`` and the rsync commands of the guides are run
as written, against temporary directories.
"""
from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

from tests.test_forward_to_memory import (  # noqa: F401  (brain is a fixture)
    HOOK,
    MCP_JSON_TEMPLATE,
    REPO_ROOT,
    Brain,
    _free_port,
    brain,
)

INSTALL = (REPO_ROOT / "scripts" / "install.sh").read_text(encoding="utf-8")


def _section(first: str, following: str) -> str:
    """The text of install.sh between two ``note`` headings."""
    return INSTALL[INSTALL.index(f'note "{first}') : INSTALL.index(f'note "{following}')]


def _run(script: str) -> None:
    preamble = "set -euo pipefail\nlog() { :; }; note() { :; }; die() { echo \"$*\" >&2; exit 1; }\n"
    subprocess.run(["bash", "-c", preamble + script], check=True, timeout=30)


def _caddy_step(etc: Path, domain: str = "", email: str = "", stubs: str = "") -> Path:
    """Run the Caddy step of install.sh with /etc/caddy moved to ``etc``."""
    etc.mkdir(exist_ok=True)
    step = _section("13. caddy", "14. start services").replace("/etc/caddy", str(etc))
    _run(
        "systemctl() { :; }\n" + stubs +
        f"DOMAIN='{domain}' ACME_EMAIL='{email}' INSTALL_DIR='{REPO_ROOT}'\n"
        f"REPO_ROOT='{REPO_ROOT}'\n" + step
    )
    return etc / "Caddyfile.d" / "gbrain.caddy"


@pytest.mark.skipif(shutil.which("caddy") is None, reason="caddy not installed")
def test_forward_reaches_memory_through_the_gateway_without_a_domain(
    tmp_path: Path, brain: Brain
) -> None:
    rendered = _caddy_step(tmp_path / "etc-caddy")
    assert rendered.exists(), "no DOMAIN: the installer set up no gateway"

    # Same file, moved to free ports and a writable log.
    port = _free_port()
    config = rendered.read_text(encoding="utf-8")
    assert ":8765 {" in config and "bind 127.0.0.1" in config
    config = (
        config.replace(":8765 {", f":{port} {{")
        .replace("127.0.0.1:8767", brain.url.split("/")[2])
        .replace("/var/log/caddy", str(tmp_path))
    )
    caddyfile = tmp_path / "Caddyfile"
    caddyfile.write_text("{\n    admin off\n}\n" + config, encoding="utf-8")
    proxy = subprocess.Popen(
        ["caddy", "run", "--config", str(caddyfile), "--adapter", "caddyfile"],
        env={"PATH": os.environ["PATH"], "HOME": str(tmp_path)},
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 20
        while True:
            try:
                socket.create_connection(("127.0.0.1", port), timeout=1).close()
                break
            except OSError:
                assert proxy.poll() is None and time.monotonic() < deadline
                time.sleep(0.1)

        # .mcp.json exactly as install-local.sh renders it, MCP_HOST = the gateway.
        home = tmp_path / "inbox"
        (home / ".claude").mkdir(parents=True)
        (home / ".claude" / ".mcp.json").write_text(
            MCP_JSON_TEMPLATE.read_text(encoding="utf-8")
            .replace("${MCP_HOST}", f"http://127.0.0.1:{port}")
            .replace("${INBOX_BEARER}", "test-token"),
            encoding="utf-8",
        )
        done = subprocess.run(
            ["bash", str(HOOK), "Мысль без домена", "", "telegram"],
            env={"PATH": os.environ["PATH"], "INBOX_AGENT_HOME": str(home)},
            capture_output=True, encoding="utf-8", check=True, timeout=40,
        )
    finally:
        proxy.terminate()
        proxy.wait(timeout=10)

    assert done.stdout == ""
    assert len(list((brain.vault / "50-external" / "text").glob("*.md"))) == 1


@pytest.mark.parametrize(
    ("domain", "email"),
    [("", ""), ("mcp.example.com", "")],
    ids=["rerun-without-domain", "email-missing"],
)
def test_rerun_keeps_the_domain_gateway(tmp_path: Path, domain: str, email: str) -> None:
    etc = tmp_path / "etc-caddy"
    rendered = _caddy_step(etc, "mcp.example.com", "you@example.com")
    before = rendered.read_text(encoding="utf-8")
    assert "mcp.example.com {" in before

    _caddy_step(etc, domain, email)

    assert rendered.read_text(encoding="utf-8") == before


def test_reinstall_from_the_same_directory_keeps_the_domain(tmp_path: Path) -> None:
    """AGENT.md installs from /opt/gbrain, whose .env holds DOMAIN."""
    etc = tmp_path / "etc"
    etc.mkdir()
    helpers = INSTALL[INSTALL.index("# 0. Logging helpers") : INSTALL.index("REPO_ROOT=")]
    _run(
        helpers
        + "chown() { :; }\n"
        f"ETC_DIR='{etc}' INSTALL_DIR='{tmp_path}' SERVICE_USER=gbrain\n"
        "PG_HOST=h PG_PORT=1 PG_DATABASE=d PG_USER=u PG_PASSWORD=p VAULT_ROOT=v\n"
        "LOG_DIR=l STATE_DIR=s MCP_MEMORY_PORT=1 MCP_RECALL_PORT=2 MCP_SWARM_PORT=3\n"
        "DOMAIN=mcp.example.com ACME_EMAIL=you@example.com\n"
        + _section("8. secrets.env", "9. migrations")
    )

    env = (tmp_path / ".env").read_text(encoding="utf-8").splitlines()
    assert "DOMAIN=mcp.example.com" in env
    assert "ACME_EMAIL=you@example.com" in env


def _installed_server(tmp_path: Path) -> tuple[Path, Path, list[Path]]:
    """A fresh clone, and a server directory that has been in use."""
    repo, server = tmp_path / "repo", tmp_path / "server"
    (repo / "services").mkdir(parents=True)
    (repo / "services" / "new.py").write_text("new\n", encoding="utf-8")
    kept = [
        server / "vault" / "50-external" / "note.md",
        server / "secrets" / "admin.token",
        server / ".env",
    ]
    for path in kept:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("precious\n", encoding="utf-8")
    return repo, server, kept


@pytest.mark.skipif(shutil.which("rsync") is None, reason="rsync not installed")
def test_installer_upgrade_keeps_the_notes(tmp_path: Path) -> None:
    repo, server, kept = _installed_server(tmp_path)

    _run(
        "chown() { :; }; sudo() { :; }\n"
        f"REPO_ROOT='{repo}' INSTALL_DIR='{server}' SERVICE_USER=gbrain LOG_DIR=l STATE_DIR=s\n"
        f"VAULT_ROOT='{server}/vault'\n"
        + _section("5. sync repo", "6. python venv")
    )

    assert (server / "services" / "new.py").exists()
    assert [p for p in kept if not p.exists()] == []


@pytest.mark.skipif(shutil.which("rsync") is None, reason="rsync not installed")
@pytest.mark.parametrize("guide", ["AGENT.md", "docs/setup.md"])
def test_documented_push_keeps_the_notes(tmp_path: Path, guide: str) -> None:
    repo, server, kept = _installed_server(tmp_path)
    text = (REPO_ROOT / guide).read_text(encoding="utf-8")
    start = text.index("rsync -avz")
    command = text[start : text.index("```", start)]
    command = (
        command.replace("<USER>@<VPS_IP>:/opt/gbrain/", f"{server}/")
        .replace("~/public-gbrain-agentos/", "./")
    )

    subprocess.run(["bash", "-c", command], cwd=repo, check=True, timeout=30)

    assert (server / "services" / "new.py").exists()
    assert [p for p in kept if not p.exists()] == []


def _step_commands(heading: str) -> str:
    """The first bash block under a heading of AGENT.md."""
    text = (REPO_ROOT / "AGENT.md").read_text(encoding="utf-8")
    start = text.index("```bash\n", text.index(f"### {heading}")) + len("```bash\n")
    return text[start : text.index("```", start)]


def test_agent_led_install_sets_up_the_domain(tmp_path: Path) -> None:
    server = tmp_path / "gbrain"
    (server / "scripts").mkdir(parents=True)
    (server / "scripts" / "smoke-test.sh").write_text(
        f"echo \"$MCP_BASE\" >> '{tmp_path}/smoke.log'\n", encoding="utf-8"
    )
    # Answers as the user gave them; ssh and sudo run the command here.
    shims = (
        'ssh() { shift; eval "$1"; }\nsudo() { [ "$1" = -u ] && shift 2; "$@"; }\nexport -f sudo\n'
        f"curl() {{ echo \"$@\" >> '{tmp_path}/curl.log'; }}\n"
        "getent() { :; }\n"
    )

    def answered(commands: str) -> str:
        return (
            commands.replace("<USER>@<VPS_IP>", "root@server")
            .replace("<DOMAIN>", "mcp.example.com")
            .replace("<EMAIL>", "you@example.com")
            .replace("/opt/gbrain", str(server))
        )

    _run(shims + answered(_step_commands("Step 2a:")))
    etc = tmp_path / "etc-caddy"
    etc.mkdir()
    step = _section("13. caddy", "14. start services").replace("/etc/caddy", str(etc))
    _run(
        "systemctl() { :; }\n"
        f"set -a; . '{server}/.env'; set +a\nINSTALL_DIR='{REPO_ROOT}'\n" + step
    )
    _run(shims + answered(_step_commands("Step 5a:")))

    gateway = (etc / "Caddyfile.d" / "gbrain.caddy").read_text(encoding="utf-8")
    assert "mcp.example.com {" in gateway and "tls you@example.com" in gateway
    assert "https://mcp.example.com/" in (tmp_path / "curl.log").read_text(encoding="utf-8")
    assert (tmp_path / "smoke.log").read_text(encoding="utf-8") == "https://mcp.example.com\n"


@pytest.mark.parametrize("unit", ["recall-mcp", "ingest-worker"])
def test_service_finds_the_model_the_installer_downloaded(tmp_path: Path, unit: str) -> None:
    """fastembed looks where FASTEMBED_CACHE_PATH says, and nowhere else."""
    template = REPO_ROOT / "systemd" / f"{unit}.service.template"
    env = {"PATH": os.environ["PATH"]}
    for line in template.read_text(encoding="utf-8").splitlines():
        if line.startswith("Environment="):
            key, _, value = line.removeprefix("Environment=").partition("=")
            env[key] = value.replace("{{STATE_DIR}}", str(tmp_path))

    code = "from fastembed.common.utils import define_cache_dir as d; print(d())"
    done = subprocess.run(
        [sys.executable, "-c", code],
        env=env, capture_output=True, encoding="utf-8", check=True, timeout=60,
    )

    assert done.stdout.strip() == str(tmp_path / "fastembed")


def test_install_goes_on_when_the_local_gateway_cannot_start(tmp_path: Path) -> None:
    """The services listen on their own ports either way."""
    etc = tmp_path / "etc"
    etc.mkdir()
    step = _section("13. caddy", "14. start services").replace("/etc/caddy", str(etc))

    _run("systemctl() { return 1; }\n" f"DOMAIN='' ACME_EMAIL='' INSTALL_DIR='{REPO_ROOT}'\n" + step)


# /etc/caddy/Caddyfile as the Ubuntu package ships it: a welcome page on port 80.
STOCK_CADDYFILE = """\
# The Caddyfile is an easy way to configure your Caddy web server.
# https://caddyserver.com/docs/caddyfile

:80 {
\t# Set this path to your site's directory.
\troot * /usr/share/caddy

\t# Enable the static file server.
\tfile_server

\t# Another common task is to set up a reverse proxy:
\t# reverse_proxy localhost:8080
}
"""


def _listeners(main: Path) -> list[str]:
    """The addresses Caddy would open with this configuration."""
    done = subprocess.run(
        ["caddy", "adapt", "--config", str(main), "--adapter", "caddyfile"],
        capture_output=True, encoding="utf-8", check=True, timeout=30,
    )
    servers = json.loads(done.stdout)["apps"]["http"]["servers"].values()
    return sorted(address for server in servers for address in server["listen"])


@pytest.mark.skipif(shutil.which("caddy") is None, reason="caddy not installed")
@pytest.mark.parametrize(
    "imported", ["", "import Caddyfile.d/*.caddy\n"], ids=["fresh", "installed-before"]
)
def test_without_a_domain_nothing_listens_in_public(tmp_path: Path, imported: str) -> None:
    etc = tmp_path / "etc-caddy"
    etc.mkdir()
    main = etc / "Caddyfile"
    main.write_text(STOCK_CADDYFILE + imported, encoding="utf-8")

    _caddy_step(etc)

    assert _listeners(main) == ["127.0.0.1:8765"]
    assert (etc / "Caddyfile.dist").read_text(encoding="utf-8") == STOCK_CADDYFILE + imported


def test_stock_caddyfile_copy_never_overwrites_an_earlier_one(tmp_path: Path) -> None:
    etc, said = tmp_path / "etc-caddy", tmp_path / "log"
    etc.mkdir()
    main = etc / "Caddyfile"
    main.write_text(STOCK_CADDYFILE, encoding="utf-8")
    main.chmod(0o640)
    (etc / "Caddyfile.dist").write_text("operator backup\n", encoding="utf-8")
    (etc / "Caddyfile.dist.1").symlink_to(etc / "gone")
    log_stub = f"log() {{ echo \"$*\" >> '{said}'; }}\n"

    _caddy_step(etc, stubs=log_stub)
    _caddy_step(etc, stubs=log_stub)

    assert (etc / "Caddyfile.dist").read_text(encoding="utf-8") == "operator backup\n"
    assert (etc / "Caddyfile.dist.1").is_symlink() and not (etc / "gone").exists()
    copy = etc / "Caddyfile.dist.2"
    assert copy.read_text(encoding="utf-8") == STOCK_CADDYFILE
    was, now = main.stat(), copy.stat()
    assert (now.st_mode & 0o777, now.st_uid, now.st_gid) == (0o640, was.st_uid, was.st_gid)
    assert sorted(path.name for path in etc.glob("Caddyfile.dist*")) == [
        "Caddyfile.dist", "Caddyfile.dist.1", "Caddyfile.dist.2"
    ], "a second run made another copy"
    assert f"(the original: {copy})" in said.read_text(encoding="utf-8")


def test_failed_caddyfile_copy_stops_the_installer(
    tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    etc = tmp_path / "etc-caddy"
    etc.mkdir()
    main = etc / "Caddyfile"
    main.write_text(STOCK_CADDYFILE, encoding="utf-8")

    with pytest.raises(subprocess.CalledProcessError):
        _caddy_step(etc, stubs="cp() { return 1; }\n")

    assert f"could not copy {main} to {etc / 'Caddyfile.dist'}" in capfd.readouterr().err
    assert main.read_text(encoding="utf-8") == STOCK_CADDYFILE


@pytest.mark.parametrize(
    ("domain", "content"),
    [
        ("", ":80 {\n    root * /srv/my-site\n    file_server\n}\n"),
        ("", STOCK_CADDYFILE + "blog.example.com {\n    respond ok\n}\n"),
        ("mcp.example.com", STOCK_CADDYFILE),
    ],
    ids=["own-site", "stock-plus-own-site", "with-a-domain"],
)
def test_other_caddyfiles_are_left_alone(tmp_path: Path, domain: str, content: str) -> None:
    etc = tmp_path / "etc-caddy"
    etc.mkdir()
    main = etc / "Caddyfile"
    main.write_text(content, encoding="utf-8")

    _caddy_step(etc, domain, "you@example.com" if domain else "")

    assert main.read_text(encoding="utf-8") == content + "import Caddyfile.d/*.caddy\n"
