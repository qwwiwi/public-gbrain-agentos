"""Running ``scripts/install.sh`` again, or from the install directory itself.

Sections of the script are run as written, against temporary directories, with
the commands that need root or a server replaced.
"""
from __future__ import annotations

import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

from tests.test_install_without_domain import INSTALL, REPO_ROOT, _caddy_step, _section

pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="bash not installed")

# Section 0 of the script: whatever it defines for the later steps.
HELPERS = INSTALL[INSTALL.index("# 0. Logging helpers") : INSTALL.index("REPO_ROOT=")]

STUBS = (
    "chown() { :; }\nsystemctl() { :; }\n"
    # Role and database "exist"; arguments and stdin are kept for the assertions.
    'sudo() { printf "%s\\n" "$*" >> "$PSQL_LOG"; cat >> "$PSQL_LOG.stdin"; echo 1; }\n'
)


def _bash(script: str, path: str | None = None) -> str:
    done = subprocess.run(
        [shutil.which("bash") or "bash", "-c", "set -euo pipefail\n" + script],
        env={"PATH": path or os.environ["PATH"]},
        stdin=subprocess.DEVNULL,
        capture_output=True,
        encoding="utf-8",
        timeout=60,
    )
    assert done.returncode == 0, done.stderr[-2000:]
    return done.stdout


class Server:
    """An install directory and /etc/gbrain, and the checkout being installed."""

    def __init__(self, root: Path) -> None:
        self.install, self.etc = root / "opt", root / "etc"
        self.repo = root / "clone"
        self.psql_log = root / "psql.log"
        self.caddy = root / "caddy"
        self.gateway = self.caddy / "Caddyfile.d" / "gbrain.caddy"
        for directory in (self.install, self.etc, self.repo):
            directory.mkdir()
        self.env_file = self.install / ".env"
        self.secrets = self.etc / "secrets.env"

    def run_install(self, repo: Path | None = None) -> str:
        """Steps 2, 7 and 8: read settings, set up the role, save settings."""
        return _bash(
            HELPERS
            + STUBS
            + f"REPO_ROOT='{repo or self.install}' INSTALL_DIR='{self.install}'\n"
            + f"ETC_DIR='{self.etc}' PSQL_LOG='{self.psql_log}'\n"
            + _section("2. Loading .env", "3. apt packages").replace("/etc/caddy", str(self.caddy))
            + _section("7. postgres", "8. secrets.env")
            + _section("8. secrets.env", "9. migrations")
            + 'echo "USED DOMAIN=$DOMAIN DB=$PG_DATABASE"\n'
            + 'echo "USED EMAIL=$ACME_EMAIL"\n'
        )

    def sql(self) -> str:
        """What psql was given on stdin."""
        return Path(f"{self.psql_log}.stdin").read_text(encoding="utf-8")

    @staticmethod
    def values(path: Path) -> dict[str, str]:
        """What a shell reading the file ends up with."""
        pairs = (
            line.split("=", 1)
            for line in path.read_text(encoding="utf-8").splitlines()
            if "=" in line and not line.startswith("#")
        )
        return {key: value for key, value in pairs}


@pytest.fixture
def server(tmp_path: Path) -> Server:
    return Server(tmp_path)


def test_rerun_keeps_added_keys_and_values(server: Server) -> None:
    server.run_install()
    password = server.values(server.secrets)["PG_PASSWORD"]
    assert len(password) == 64

    with server.secrets.open("a", encoding="utf-8") as file:
        file.write('GBRAIN_TOOLS=all\nPROVIDER_KEY="two words"\nMCP_HOST=0.0.0.0\n')
    # No newline at the end: the next run must not glue a line to this one.
    with server.env_file.open("a", encoding="utf-8") as file:
        file.write("MY_KEY=1")
    server.env_file.chmod(0o644)
    before = server.secrets.read_text(), server.env_file.read_text()

    server.run_install()

    assert (server.secrets.read_text(), server.env_file.read_text()) == before
    for path in (server.secrets, server.env_file):
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    # Process arguments are visible to every user of the server.
    assert password not in server.psql_log.read_text()
    altered = [c for c in server.sql().splitlines() if "ALTER USER" in c]
    assert len(altered) == 2 and f"PASSWORD '{password}'" in altered[1]


def test_rerun_adds_only_what_is_missing(server: Server) -> None:
    server.secrets.write_text("PG_PASSWORD=saved\nVAULT_ROOT=/srv/notes", encoding="utf-8")

    server.run_install()

    lines = server.secrets.read_text(encoding="utf-8").splitlines()
    assert lines[:2] == ["PG_PASSWORD=saved", "VAULT_ROOT=/srv/notes"]
    keys = [line.split("=")[0] for line in lines if not line.startswith("#")]
    assert sorted(keys) == sorted(set(keys))
    assert {"PG_HOST", "MCP_HOST", "FASTMCP_STATELESS_HTTP"} <= set(keys)
    assert server.values(server.env_file)["VAULT_ROOT"] == "/srv/notes"


def test_database_is_set_up_with_the_values_the_services_read(server: Server) -> None:
    server.secrets.write_text(
        'PG_DATABASE=mybrain\nPG_PASSWORD="kept-secret"\n', encoding="utf-8"
    )
    server.env_file.write_text("PG_PASSWORD=other-secret\n", encoding="utf-8")

    out = server.run_install()

    calls = server.psql_log.read_text(encoding="utf-8")
    assert "kept-secret" not in calls
    assert "PASSWORD 'kept-secret'" in server.sql() and "datname='mybrain'" in calls
    assert "PG_PASSWORD" in out and "secrets.env" in out
    assert "kept-secret" not in out and "other-secret" not in out


def test_value_saved_on_the_server_wins_over_another_checkout(server: Server) -> None:
    server.env_file.write_text("DOMAIN=old.example.com\n", encoding="utf-8")
    (server.repo / ".env").write_text("DOMAIN=new.example.com\n", encoding="utf-8")

    out = server.run_install(server.repo)

    assert "USED DOMAIN=old.example.com" in out
    assert server.values(server.env_file)["DOMAIN"] == "old.example.com"
    assert "WARNING: DOMAIN" in out


def test_empty_saved_value_is_filled_from_the_new_settings(server: Server) -> None:
    server.env_file.write_text("DOMAIN=\nACME_EMAIL=\n", encoding="utf-8")
    (server.repo / ".env").write_text(
        "DOMAIN=mcp.example.com  # mine\nACME_EMAIL=you@example.com\n", encoding="utf-8"
    )

    server.run_install(server.repo)

    saved = server.values(server.env_file)
    assert saved["DOMAIN"] == "mcp.example.com"
    assert saved["ACME_EMAIL"] == "you@example.com"
    # One line per key: the Python .env loader takes the first, a shell the last.
    assert server.env_file.read_text(encoding="utf-8").count("DOMAIN=") == 1


def test_comment_after_a_value_is_not_part_of_it(server: Server) -> None:
    server.env_file.write_text("DOMAIN=mcp.example.com  # mine\n", encoding="utf-8")

    assert "USED DOMAIN=mcp.example.com DB=gbrain\n" in server.run_install()


def test_migrations_go_to_the_database_the_installer_chose(tmp_path: Path) -> None:
    (tmp_path / "scripts").mkdir()
    (tmp_path / "migrations").mkdir()
    shutil.copy(REPO_ROOT / "scripts" / "migrate.sh", tmp_path / "scripts")
    (tmp_path / "migrations" / "001.sql").write_text("SELECT 1;\n", encoding="utf-8")
    (tmp_path / ".env").write_text("PG_DATABASE=stale\n", encoding="utf-8")

    _bash(
        f"sudo() {{ echo \"$*\" >> '{tmp_path}/calls'; cat >/dev/null 2>&1 || true; }}\n"
        "export -f sudo\n"
        f"PG_DATABASE=chosen bash '{tmp_path}/scripts/migrate.sh' </dev/null\n"
    )

    calls = (tmp_path / "calls").read_text(encoding="utf-8")
    assert "-d chosen" in calls and "stale" not in calls


@pytest.mark.parametrize("through_link", [False, True], ids=["same-path", "symlink"])
def test_install_from_the_install_directory_itself(
    tmp_path: Path, through_link: bool
) -> None:
    """A clean Ubuntu 24.04, no rsync, the code unpacked right into INSTALL_DIR."""
    install = tmp_path / "gbrain"
    (install / "services").mkdir(parents=True)
    (install / "services" / "app.py").write_text("code\n", encoding="utf-8")
    source = install
    if through_link:
        source = tmp_path / "link"
        source.symlink_to(install)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "cp").symlink_to(shutil.which("cp") or "/bin/cp")

    out = _bash(
        'log() { echo "$*"; }; note() { :; }; chown() { :; }; sudo() { :; }\n'
        f"REPO_ROOT='{source}' INSTALL_DIR='{install}' SERVICE_USER=g LOG_DIR=l STATE_DIR=s\n"
        f"VAULT_ROOT='{install}/vault'\n"
        + _section("5. sync repo", "6. python venv"),
        path=str(bin_dir),
    )

    assert "not copying" in out
    assert (install / "services" / "app.py").read_text(encoding="utf-8") == "code\n"


def test_rsync_comes_with_the_other_packages(tmp_path: Path) -> None:
    """The one way of copying has to exist on a clean server."""
    step = _section("3. apt packages", "4. user + directories")
    step = step.replace("/etc/apt", str(tmp_path)).replace("/usr/share/keyrings", str(tmp_path))
    (tmp_path / "sources.list.d").mkdir()

    out = _bash(
        "log() { :; }; note() { :; }\nVERSION_ID=24.04 VERSION_CODENAME=noble\n"
        'apt-get() { echo "apt-get $*"; }; add-apt-repository() { :; }\n'
        "curl() { :; }; gpg() { :; }; install() { :; }\n" + step
    )

    assert "rsync" in out.split()


@pytest.mark.parametrize("busy", [2, 1000], ids=["freed", "never-freed"])
def test_apt_waits_while_a_new_server_updates_itself(tmp_path: Path, busy: int) -> None:
    """Every apt-get waits for the package lock; update, which cannot, is retried."""
    step = _section("3. apt packages", "4. user + directories")
    step = step.replace("/etc/apt", str(tmp_path)).replace("/usr/share/keyrings", str(tmp_path))
    (tmp_path / "sources.list.d").mkdir()
    # A program, not a shell function: the installer's own wrapper must reach it.
    apt, calls = tmp_path / "apt-get", tmp_path / "calls"
    apt.write_text(
        f'#!/bin/bash\necho "$*" >> "{calls}"\n'
        # The first $busy updates find the package list locked.
        f'case " $* " in *" update "*) [ "$(grep -c update "{calls}")" -gt {busy} ] || exit 100 ;; esac\n',
        encoding="utf-8",
    )
    apt.chmod(0o755)

    done = subprocess.run(
        ["bash", "-c",
         "set -euo pipefail\n" + HELPERS + "note() { :; }\nVERSION_ID=24.04 VERSION_CODENAME=noble\n"
         "sleep() { :; }; add-apt-repository() { :; }\n"
         "curl() { :; }; gpg() { :; }; install() { :; }\n" + step],
        env={"PATH": f"{tmp_path}:{os.environ['PATH']}"},
        stdin=subprocess.DEVNULL, capture_output=True, encoding="utf-8", timeout=60,
    )

    seen = calls.read_text(encoding="utf-8").splitlines()
    assert all(line.startswith("-o DPkg::Lock::Timeout=600 ") for line in seen), seen
    assert "installer waits" in done.stdout
    if busy == 2:
        assert done.returncode == 0, done.stderr
        assert [line.split()[2] for line in seen[:3]] == ["update"] * 3
        assert "postgresql-16" in seen[-1].split()
    else:
        assert done.returncode != 0
        assert len(seen) == 30 and all(" update " in line for line in seen), "no end to retries"


def test_saved_env_file_is_read_not_executed(server: Server) -> None:
    """The service user owns it, and the installer runs as root."""
    marker = server.install.parent / "ran"
    server.env_file.write_text(
        f'DOMAIN="old.example.com"  # mine\nVAULT_ROOT=$(touch {marker})\n', encoding="utf-8"
    )
    (server.repo / ".env").write_text("PG_DATABASE=gbrain\n", encoding="utf-8")

    out = server.run_install(server.repo)

    assert not marker.exists()
    assert "USED DOMAIN=old.example.com DB=gbrain\n" in out


@pytest.mark.parametrize(
    ("script", "given"),
    [("migrate.sh", "PG_DATABASE=gbrain"),
     ("smoke-test.sh", "MCP_MEMORY_PORT=1 MCP_RECALL_PORT=2 MCP_SWARM_PORT=3")],
)
def test_installer_steps_do_not_execute_the_saved_env_file(
    tmp_path: Path, script: str, given: str
) -> None:
    """install.sh passes what they need, and runs them as root."""
    (tmp_path / "scripts").mkdir()
    (tmp_path / "migrations").mkdir()
    shutil.copy(REPO_ROOT / "scripts" / script, tmp_path / "scripts")
    (tmp_path / ".env").write_text(f"X=$(touch {tmp_path}/ran)\n", encoding="utf-8")

    _bash(
        "sudo() { :; }; curl() { :; }\nexport -f sudo curl\n"
        f"{given} INSTALL_DIR='{tmp_path}' bash '{tmp_path}/scripts/{script}' || true\n"
    )

    assert not (tmp_path / "ran").exists()


def test_settings_are_replaced_by_rename_not_appended(server: Server) -> None:
    """A reader, or an interrupted run, never sees half a file."""
    server.secrets.write_text("PG_PASSWORD=saved\n", encoding="utf-8")
    server.env_file.write_text("MY_KEY=1\n", encoding="utf-8")
    # A second name for each file as it was: writing in place would change it.
    old_secrets, old_env = server.etc / "old-secrets", server.install / "old-env"
    os.link(server.secrets, old_secrets)
    os.link(server.env_file, old_env)

    server.run_install()

    assert old_secrets.read_text(encoding="utf-8") == "PG_PASSWORD=saved\n"
    assert old_env.read_text(encoding="utf-8") == "MY_KEY=1\n"
    assert server.values(server.secrets)["MCP_HOST"] == "127.0.0.1"
    assert server.values(server.env_file)["MY_KEY"] == "1"
    for path in (server.secrets, server.env_file):
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert sorted(p.name for p in server.etc.iterdir()) == ["old-secrets", "secrets.env"]
    assert sorted(p.name for p in server.install.iterdir()) == [".env", "old-env"]


def test_interrupted_save_leaves_the_settings_whole(server: Server) -> None:
    server.secrets.write_text("PG_PASSWORD=saved\n", encoding="utf-8")

    done = subprocess.run(
        ["bash", "-c",
         "set -euo pipefail\n" + HELPERS + "log() { :; }; note() { :; }; chown() { :; }\n"
         # The run stops with the new file written and not yet in place.
         f"mv() {{ stat -c %a \"$2\" > '{server.etc}.mode'; return 1; }}\n"
         f"ETC_DIR='{server.etc}' INSTALL_DIR='{server.install}' SERVICE_USER=gbrain\n"
         "PG_HOST=h PG_PORT=1 PG_DATABASE=d PG_USER=u PG_PASSWORD=p VAULT_ROOT=v\n"
         "LOG_DIR=l STATE_DIR=s MCP_MEMORY_PORT=1 MCP_RECALL_PORT=2 MCP_SWARM_PORT=3\n"
         "DOMAIN= ACME_EMAIL=\n" + _section("8. secrets.env", "9. migrations")],
        capture_output=True, encoding="utf-8", timeout=60,
    )

    assert done.returncode != 0
    assert server.secrets.read_text(encoding="utf-8") == "PG_PASSWORD=saved\n"
    assert [p.name for p in server.etc.iterdir()] == ["secrets.env"]
    assert Path(f"{server.etc}.mode").read_text(encoding="utf-8").strip() == "600"


def _vps_push(server: Path) -> str:
    """The rsync of install-vps.sh with a local folder for the remote one."""
    script = (REPO_ROOT / "scripts" / "install-vps.sh").read_text(encoding="utf-8")
    start = script.index("rsync -az --delete")
    last = '"$REPO_ROOT/" "$REMOTE:/tmp/gbrain-install/"'
    command = script[start : script.index(last, start) + len(last)]
    command = command.replace('  -e "${RSYNC_SSH[*]}" \\\n', "")
    return f"REPO_ROOT=.\n{command.replace('$REMOTE:/tmp/gbrain-install/', f'{server}/')}"


@pytest.mark.skipif(shutil.which("rsync") is None, reason="rsync not installed")
@pytest.mark.parametrize("copy", ["installer", "AGENT.md", "docs/setup.md", "install-vps.sh"])
def test_private_name_list_is_not_deployed(tmp_path: Path, copy: str) -> None:
    """.sanitize-private lists the names that must not leave the computer."""
    repo, server = tmp_path / "repo", tmp_path / "server"
    (repo / "services").mkdir(parents=True)
    (repo / "services" / "new.py").write_text("new\n", encoding="utf-8")
    (repo / ".sanitize-private").write_text("secret-name\n", encoding="utf-8")
    server.mkdir()

    if copy == "installer":
        _bash(
            "log() { :; }; note() { :; }; chown() { :; }; sudo() { :; }\n"
            f"REPO_ROOT='{repo}' INSTALL_DIR='{server}' SERVICE_USER=gbrain LOG_DIR=l STATE_DIR=s\n"
            f"VAULT_ROOT='{server}/vault'\n" + _section("5. sync repo", "6. python venv")
        )
    else:
        if copy == "install-vps.sh":
            command = _vps_push(server)
        else:
            text = (REPO_ROOT / copy).read_text(encoding="utf-8")
            start = text.index("rsync -avz")
            command = (
                text[start : text.index("```", start)]
                .replace("<USER>@<VPS_IP>:/opt/gbrain/", f"{server}/")
                .replace("~/public-gbrain-agentos/", "./")
            )
        subprocess.run(["bash", "-c", command], cwd=repo, check=True, timeout=30)

    assert (server / "services" / "new.py").exists()
    assert not (server / ".sanitize-private").exists()


# The gateway file as versions before 0.2.0 made it, here for "example.com".
OLD_GATEWAY = """\
# gbrain MCP gateway — path-based routing
mcp.{example.com} {
    tls {you@example.com}

    @memory path /memory/*
    handle @memory {
        reverse_proxy 127.0.0.1:8767
    }
}
"""
# The braces made it useless, so whoever used a domain took them out.
OLD_GATEWAY_REPAIRED = OLD_GATEWAY.replace("{example.com}", "example.com").replace(
    "{you@example.com}", "you@example.com"
)
OLD_SETTINGS = "DOMAIN=example.com\nACME_EMAIL=you@example.com\n"


@pytest.mark.parametrize("gateway", [OLD_GATEWAY, OLD_GATEWAY_REPAIRED], ids=["made", "repaired"])
@pytest.mark.parametrize("settings", ["on-the-computer", "on-the-server", "nowhere"])
def test_upgrade_keeps_the_address_of_an_old_bare_domain(
    server: Server, gateway: str, settings: str
) -> None:
    """Agents have https://mcp.example.com saved; nobody has to edit a file."""
    server.gateway.parent.mkdir(parents=True)
    server.gateway.write_text(gateway, encoding="utf-8")
    server.env_file.write_text("MY_KEY=1\n", encoding="utf-8")
    if settings == "on-the-computer":  # the old installer did not save it on the server
        (server.repo / ".env").write_text(OLD_SETTINGS, encoding="utf-8")
    elif settings == "on-the-server":
        server.env_file.write_text("MY_KEY=1\nexport " + OLD_SETTINGS, encoding="utf-8")

    for _ in range(2):  # the second run must not add one more "mcp."
        out = server.run_install(server.repo)
        assert "USED DOMAIN=mcp.example.com DB=" in out
        assert "USED EMAIL=you@example.com" in out
        saved = server.env_file.read_text(encoding="utf-8")
        assert saved.count("DOMAIN=") == 1 and "\nDOMAIN=mcp.example.com\n" in saved
        assert saved.startswith("MY_KEY=1\n")

    rendered = _caddy_step(server.caddy, "mcp.example.com", "you@example.com")
    assert rendered == server.gateway
    server.run_install(server.repo)
    assert server.values(server.env_file)["DOMAIN"] == "mcp.example.com"


@pytest.mark.parametrize(
    ("gateway", "domain"),
    [
        (OLD_GATEWAY.replace("{example.com}", "{mcp.example.com}"), "mcp.example.com"),
        (OLD_GATEWAY_REPAIRED.replace("mcp.example.com", "example.com"), "example.com"),
        (OLD_GATEWAY_REPAIRED, "brain.other.example"),
        (None, "example.com"),
    ],
    ids=["full-name-in-the-old-file", "address-without-mcp", "new-address", "no-gateway-yet"],
)
def test_domain_that_is_already_the_address_is_not_changed(
    server: Server, gateway: str | None, domain: str
) -> None:
    if gateway is not None:
        server.gateway.parent.mkdir(parents=True)
        server.gateway.write_text(gateway, encoding="utf-8")
    (server.repo / ".env").write_text(
        f"DOMAIN={domain}\nACME_EMAIL=you@example.com\n", encoding="utf-8"
    )

    assert f"USED DOMAIN={domain} DB=" in server.run_install(server.repo)


def test_address_changed_after_the_upgrade_is_respected(server: Server) -> None:
    """In the current format "example.com" means exactly that."""
    _caddy_step(server.caddy, "mcp.example.com", "you@example.com")
    server.env_file.write_text(OLD_SETTINGS, encoding="utf-8")

    assert "USED DOMAIN=example.com DB=" in server.run_install()


@pytest.mark.skipif(shutil.which("rsync") is None, reason="rsync not installed")
@pytest.mark.parametrize("user", ["root", "ubuntu"])
def test_install_from_the_computer_to_a_server_without_rsync(tmp_path: Path, user: str) -> None:
    """A minimal Ubuntu has none. ssh runs the command here, with its own PATH."""
    repo, remote, bin_dir = tmp_path / "repo", tmp_path / "staging", tmp_path / "remote-bin"
    (repo / "scripts").mkdir(parents=True)
    shutil.copy(REPO_ROOT / "scripts" / "install-vps.sh", repo / "scripts")
    (repo / "scripts" / "install.sh").write_text("echo INSTALLED\n", encoding="utf-8")
    bin_dir.mkdir()
    for tool in ("bash", "mkdir", "chmod", "ln", "env", "cat"):
        (bin_dir / tool).symlink_to(shutil.which(tool) or tool)
    for name, body in {
        # sudo -n CMD, sudo -E CMD
        "sudo": 'while [ "${1#-}" != "$1" ]; do shift; done\nexec "$@"',
        "true": "exit 0",
        "apt-get": (
            f'echo "$*" >> "{tmp_path}/apt"\ncase "$*" in *install*rsync*) '
            f'ln -s "{shutil.which("rsync")}" "{bin_dir}/rsync" ;; esac'
        ),
    }.items():
        (bin_dir / name).write_text(f"#!/bin/bash\n{body}\n", encoding="utf-8")
        (bin_dir / name).chmod(0o755)
    local = tmp_path / "local-bin"
    local.mkdir()
    (local / "ssh").write_text(
        "#!/bin/bash\n"
        'while :; do case "$1" in -[oli]) shift 2 ;; -*) shift ;; *) break ;; esac; done\n'
        f'shift; command="$*"; export PATH="{bin_dir}"\n'
        f'exec bash -c "${{command//\\/tmp\\/gbrain-install/{remote}}}"\n',
        encoding="utf-8",
    )
    (local / "ssh").chmod(0o755)

    for _ in range(2):
        done = subprocess.run(
            ["bash", str(repo / "scripts" / "install-vps.sh"), f"{user}@server.example"],
            env={"PATH": f"{local}:{os.environ['PATH']}", "HOME": str(tmp_path)},
            stdin=subprocess.DEVNULL, capture_output=True, encoding="utf-8", timeout=60,
        )
        assert done.returncode == 0, done.stderr
        assert "INSTALLED" in done.stdout

    assert (remote / "scripts" / "install.sh").is_file()
    apt = (tmp_path / "apt").read_text(encoding="utf-8").splitlines()
    assert len([line for line in apt if "install" in line]) == 1, "installed twice"


def test_missing_rsync_on_the_computer_is_explained(tmp_path: Path) -> None:
    for tool in ("bash", "dirname", "date"):
        (tmp_path / tool).symlink_to(shutil.which(tool) or tool)

    done = subprocess.run(
        ["bash", str(REPO_ROOT / "scripts" / "install-vps.sh"), "root@server.example"],
        env={"PATH": str(tmp_path)}, capture_output=True, encoding="utf-8", timeout=30,
    )

    assert done.returncode != 0
    assert "rsync" in done.stderr and "sudo apt install rsync" in done.stderr
