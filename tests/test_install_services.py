"""The installer either leaves a working server or says what is wrong.

Sections of ``scripts/install.sh`` and ``scripts/smoke-test.sh`` are run as
written, against temporary directories, with the commands that need root or a
server replaced.
"""
from __future__ import annotations

import http.server
import json
import os
import re
import shutil
import subprocess
import sys
import threading
from collections.abc import Iterator
from pathlib import Path

import pytest

from tests.test_install_without_domain import INSTALL, REPO_ROOT, _caddy_step, _section

pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="bash not installed")

HELPERS = INSTALL[INSTALL.index("# 0. Logging helpers") : INSTALL.index("REPO_ROOT=")]
# The services that load the embedding model.
MODEL_UNITS = ("recall-mcp", "ingest-worker")
ALL_UNITS = ("memory-mcp", "recall-mcp", "swarm-mcp", "swarm-worker", "ingest-worker")


def _run(script: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", "-c", "set -euo pipefail\n" + HELPERS + script],
        env={"PATH": os.environ["PATH"]},
        stdin=subprocess.DEVNULL,
        capture_output=True,
        encoding="utf-8",
        timeout=60,
    )


def _render_units(tmp_path: Path, **values: str) -> dict[str, str]:
    """Step 12 of install.sh with /etc/systemd/system moved to ``tmp_path``."""
    paths = {
        "INSTALL_DIR": str(REPO_ROOT),
        "SERVICE_USER": "gbrain",
        "ETC_DIR": "/etc/gbrain",
        "LOG_DIR": "/var/log/gbrain",
        "STATE_DIR": "/var/lib/gbrain",
        "VAULT_ROOT": "/opt/gbrain/vault",
        **values,
    }
    out = tmp_path / "systemd-out"
    out.mkdir(exist_ok=True)
    step = _section("12. systemd units", "13. caddy").replace("/etc/systemd/system", str(out))
    done = _run(
        "systemctl() { :; }\n"
        + "".join(f"{key}='{value}'\n" for key, value in paths.items())
        + step
    )
    assert done.returncode == 0, done.stderr
    return {
        name: (out / f"gbrain-{name}.service").read_text(encoding="utf-8")
        for name in ALL_UNITS
    }


def _environment(unit: str) -> dict[str, str]:
    return dict(re.findall(r"^Environment=([A-Z_]+)=(.*)$", unit, re.MULTILINE))


def _writable(unit: str) -> list[str]:
    return re.findall(r"^ReadWritePaths=(.*)$", unit, re.MULTILINE)[0].split()


def _inside(path: str, roots: list[str]) -> bool:
    return any(path == root or path.startswith(root + "/") for root in roots)


@pytest.mark.parametrize("name", MODEL_UNITS)
def test_model_libraries_write_only_where_the_unit_may(tmp_path: Path, name: str) -> None:
    """Under ProtectSystem=strict every cache has to be in ReadWritePaths."""
    pytest.importorskip("huggingface_hub")
    unit = _render_units(tmp_path)[name]
    # systemd gives the service the home directory of its user unless told more.
    env = {"HOME": "/opt/gbrain", "PATH": os.environ["PATH"], **_environment(unit)}
    env["PYTHONPATH"] = os.pathsep.join(p for p in sys.path if p)

    out = subprocess.run(
        [sys.executable, "-c",
         "import json; from huggingface_hub import constants as c; "
         "print(json.dumps([c.HF_HOME, c.HF_HUB_CACHE, c.HF_XET_CACHE]))"],
        env=env, capture_output=True, encoding="utf-8", check=True,
    ).stdout

    assert [p for p in json.loads(out) if not _inside(p, _writable(unit))] == []


def _model_step(tmp_path: Path, python: str, secrets: str = "") -> subprocess.CompletedProcess[str]:
    install, etc, state = tmp_path / "opt", tmp_path / "etc", tmp_path / "state"
    for directory in (install / ".venv" / "bin", etc, state):
        directory.mkdir(parents=True, exist_ok=True)
    fake = install / ".venv" / "bin" / "python"
    fake.write_text(f"#!/bin/sh\n{python}\n", encoding="utf-8")
    fake.chmod(0o755)
    (etc / "secrets.env").write_text(secrets, encoding="utf-8")
    return _run(
        # sudo -u gbrain <command>, without -E: nothing of root's environment.
        'sudo() { [ "$1" = -u ] || { echo "unexpected sudo $1" >&2; return 9; }; shift 2; "$@"; }\n'
        f"INSTALL_DIR='{install}' STATE_DIR='{state}' ETC_DIR='{etc}' SERVICE_USER=gbrain\n"
        f"REPO_ROOT='{tmp_path / 'clone'}'\n"
        + _section("11. FastEmbed", "12. systemd units")
    )


def test_model_is_downloaded_with_the_environment_of_the_services(tmp_path: Path) -> None:
    done = _model_step(tmp_path, f"env > '{tmp_path}/env'")

    assert done.returncode == 0, done.stderr
    used = dict(
        line.split("=", 1)
        for line in (tmp_path / "env").read_text(encoding="utf-8").splitlines()
        if "=" in line
    )
    units = _render_units(tmp_path, STATE_DIR=str(tmp_path / "state"))
    for name in MODEL_UNITS:
        unit = _environment(units[name])
        for key in ("HOME", "HF_HOME", "FASTEMBED_CACHE_PATH"):
            assert used.get(key) == unit.get(key), f"{name}: {key}"


def test_model_the_services_are_configured_with_is_downloaded(tmp_path: Path) -> None:
    done = _model_step(
        tmp_path, f"echo \"$*\" > '{tmp_path}/args'", "FASTEMBED_MODEL=my/model\n"
    )

    assert done.returncode == 0, done.stderr
    assert (tmp_path / "args").read_text(encoding="utf-8").split()[-1] == "my/model"


def test_installer_stops_when_the_model_is_not_there(tmp_path: Path) -> None:
    done = _model_step(tmp_path, "echo 'Permission denied' >&2; exit 1")

    assert done.returncode != 0, "the installer went on without the model"
    assert "model" in done.stderr
    assert f"sudo bash {tmp_path / 'clone'}/scripts/install.sh" in done.stderr


def _final_check(
    tmp_path: Path, systemctl: str = "", smoke: str = "exit 0", gateway: str | None = None
) -> subprocess.CompletedProcess[str]:
    """Steps 14 and 15: start the services, then make sure they work."""
    install = tmp_path / "opt"
    (install / "scripts").mkdir(parents=True, exist_ok=True)
    script = install / "scripts" / "smoke-test.sh"
    script.write_text(
        "#!/usr/bin/env bash\n"
        f"echo \"base=${{MCP_BASE:-}} resolve=${{MCP_RESOLVE:-}} dir=${{INSTALL_DIR:-}}\" >> '{tmp_path}/smoke'\n"
        f"{smoke}\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    gateway_file = tmp_path / "gbrain.caddy"
    gateway_file.write_text(
        ":8765 {\n    bind 127.0.0.1\n}\n" if gateway is None else gateway, encoding="utf-8"
    )
    return _run(
        "systemctl() {\n"
        f"  echo \"$*\" >> '{tmp_path}/systemctl'\n"
        f"{systemctl}\n"
        '  case "$1" in show) echo 0 ;; esac\n'
        "}\n"
        f"INSTALL_DIR='{install}' REPO_ROOT='{tmp_path / 'clone'}' GATEWAY_FILE='{gateway_file}'\n"
        "MCP_MEMORY_PORT=1 MCP_RECALL_PORT=2 MCP_SWARM_PORT=3\n"
        "GBRAIN_START_TIMEOUT=2 GBRAIN_CHECK_INTERVAL=1\n"
        + _section("14. start services", "16. done")
        + 'echo REACHED-DONE\n'
    )


def test_working_server_passes(tmp_path: Path) -> None:
    done = _final_check(tmp_path)

    assert done.returncode == 0, done.stderr
    assert "REACHED-DONE" in done.stdout
    probes = (tmp_path / "smoke").read_text(encoding="utf-8")
    assert "base= " in probes, "the services themselves were not asked"
    assert "base=http://127.0.0.1:8765 " in probes, "the gateway was not asked"
    assert f"dir={tmp_path / 'opt'}" in probes


def test_rerun_restarts_the_services(tmp_path: Path) -> None:
    """enable --now leaves a running or given-up service with the old unit."""
    _final_check(tmp_path)

    calls = (tmp_path / "systemctl").read_text(encoding="utf-8").splitlines()
    for command in ("reset-failed", "restart"):
        line = next(c for c in calls if c.startswith(command + " "))
        assert all(f"gbrain-{name}" in line for name in ALL_UNITS), line


@pytest.mark.parametrize(
    ("systemctl", "smoke", "said"),
    [
        ('case "$*" in "is-active --quiet gbrain-recall-mcp") return 3 ;; esac',
         "exit 0", "gbrain-recall-mcp is not active"),
        # The restart counter grows between two looks: a crash loop.
        ('if [ "$1" = show ]; then echo "$SECONDS$RANDOM"; return 0; fi',
         "exit 0", "keeps restarting"),
        ("", "exit 1", "do not answer"),
        ("", '[ -z "${MCP_BASE:-}" ] || exit 1', "http://127.0.0.1:8765"),
    ],
    ids=["inactive", "crash-loop", "silent", "gateway"],
)
def test_broken_server_stops_the_installer(
    tmp_path: Path, systemctl: str, smoke: str, said: str
) -> None:
    done = _final_check(tmp_path, systemctl, smoke)

    assert done.returncode != 0
    assert "REACHED-DONE" not in done.stdout
    assert said in done.stderr
    assert "journalctl" in done.stderr
    assert f"sudo bash {tmp_path / 'clone'}/scripts/install.sh" in done.stderr


def test_installer_waits_for_a_slow_start(tmp_path: Path) -> None:
    slow = f"[ -e '{tmp_path}/warm' ] || {{ touch '{tmp_path}/warm'; exit 1; }}"

    done = _final_check(tmp_path, smoke=slow)

    assert done.returncode == 0, done.stderr


def test_domain_gateway_is_probed_on_this_server(tmp_path: Path) -> None:
    rendered = _caddy_step(tmp_path / "etc-caddy", "mcp.example.com", "you@example.com")

    done = _final_check(tmp_path, gateway=rendered.read_text(encoding="utf-8"))

    assert done.returncode == 0, done.stderr
    assert "base=https://mcp.example.com resolve=mcp.example.com:443:127.0.0.1" in (
        tmp_path / "smoke"
    ).read_text(encoding="utf-8")


def test_missing_gateway_is_a_failure(tmp_path: Path) -> None:
    done = _final_check(tmp_path, gateway="")

    assert done.returncode != 0
    assert "DOMAIN" in done.stderr and "ACME_EMAIL" in done.stderr


def test_gateway_hint_does_not_print_the_password(tmp_path: Path) -> None:
    done = _final_check(tmp_path, gateway="")
    env_file = tmp_path / "opt" / ".env"
    env_file.write_text(
        "PG_PASSWORD=hidden-DOMAIN=value\n"
        "export SMTP_PASSWORD=hidden-ACME_EMAIL=value\n"
        "OLD_DOMAIN=hidden.example.com\n"
        "DOMAIN=mcp.example.com\n"
        "  export ACME_EMAIL=you@example.com\n",
        encoding="utf-8",
    )
    hint = re.search(r"^Look at the reason: (.*)$", done.stderr, re.MULTILINE)
    assert hint is not None, done.stderr

    shown = _run('sudo() { "$@"; }\n' + hint.group(1) + "\n")

    assert shown.stdout.splitlines() == [
        "DOMAIN=mcp.example.com",
        "  export ACME_EMAIL=you@example.com",
    ], hint.group(1)


@pytest.mark.parametrize("name", MODEL_UNITS)
def test_memory_limit_leaves_room_for_the_model(tmp_path: Path, name: str) -> None:
    """With the model loaded a 2G unit sat exactly at its limit."""
    assert "\nMemoryMax=3G\n" in _render_units(tmp_path)[name]


@pytest.mark.parametrize("name", ["memory-mcp", "ingest-worker", "swarm-mcp"])
def test_vault_outside_the_install_directory_is_writable(tmp_path: Path, name: str) -> None:
    unit = _render_units(tmp_path, VAULT_ROOT="/srv/notes")[name]

    assert "/srv/notes" in _writable(unit)


@pytest.mark.skipif(shutil.which("rsync") is None, reason="rsync not installed")
@pytest.mark.parametrize(
    "vault",
    ["notes", "data/notes", "docs/notes"],
    ids=["top-level", "nested", "inside-a-code-folder"],
)
def test_upgrade_keeps_a_vault_with_any_name(tmp_path: Path, vault: str) -> None:
    repo, server = tmp_path / "repo", tmp_path / "server"
    for folder in ("services", "docs"):
        (repo / folder).mkdir(parents=True)
        (repo / folder / "new.txt").write_text("new\n", encoding="utf-8")
        (server / folder).mkdir(parents=True)
    (server / "services" / "removed_upstream.py").write_text("old\n", encoding="utf-8")
    note = server / vault / "50-external" / "note.md"
    note.parent.mkdir(parents=True)
    note.write_text("precious\n", encoding="utf-8")

    done = _run(
        "chown() { :; }; sudo() { :; }\n"
        f"REPO_ROOT='{repo}' INSTALL_DIR='{server}' SERVICE_USER=gbrain\n"
        f"LOG_DIR='{tmp_path}/log' STATE_DIR='{tmp_path}/state' VAULT_ROOT='{server / vault}'\n"
        + _section("5. sync repo", "6. python venv")
    )

    assert done.returncode == 0, done.stderr
    assert note.read_text(encoding="utf-8") == "precious\n"
    assert (server / "services" / "new.txt").exists()
    assert not (server / "services" / "removed_upstream.py").exists()


@pytest.mark.skipif(shutil.which("rsync") is None, reason="rsync not installed")
@pytest.mark.parametrize("guide", ["AGENT.md", "docs/setup.md"])
def test_documented_push_keeps_a_vault_with_any_name(tmp_path: Path, guide: str) -> None:
    repo, server = tmp_path / "repo", tmp_path / "server"
    (repo / "services").mkdir(parents=True)
    note = server / "notes" / "note.md"
    note.parent.mkdir(parents=True)
    note.write_text("precious\n", encoding="utf-8")
    text = (REPO_ROOT / guide).read_text(encoding="utf-8")
    start = text.index("rsync -av")
    command = (
        text[start : text.index("```", start)]
        .replace("<USER>@<VPS_IP>:/opt/gbrain/", f"{server}/")
        .replace("~/public-gbrain-agentos/", "./")
    )

    subprocess.run(["bash", "-c", command], cwd=repo, check=True, timeout=30)

    assert note.exists()


@pytest.mark.skipif(shutil.which("rsync") is None, reason="rsync not installed")
@pytest.mark.parametrize(
    ("vault", "lookalike"),
    [
        ("docs/notes[archive]", "docs/notesa"),
        ("docs/notes[1", "docs/notes1"),
        ("docs/notes]old", None),
        ("docs/all*", "docs/allotted"),
        ("docs/what?", "docs/whats"),
        ("docs/my notes", None),
        ("docs/my notes [2]", "docs/my notes 2"),
        (r"docs/back\slash", None),
        (r"docs/back\slash [1]", None),
    ],
    ids=["brackets", "open-bracket", "close-bracket", "star", "question-mark",
         "space", "space-and-brackets", "backslash", "backslash-and-brackets"],
)
def test_upgrade_takes_a_vault_name_literally(
    tmp_path: Path, vault: str, lookalike: str | None
) -> None:
    """rsync reads [, ], * and ? in a filter as a pattern, not as a name."""
    repo, server = tmp_path / "repo", tmp_path / "server"
    (repo / "docs").mkdir(parents=True)
    (repo / "docs" / "new.txt").write_text("new\n", encoding="utf-8")
    note = server / vault / "50-external" / "note.md"
    note.parent.mkdir(parents=True)
    note.write_text("precious\n", encoding="utf-8")
    # A folder gone upstream that the name, read as a pattern, would also match.
    removed = server / lookalike / "old.py" if lookalike else None
    if removed:
        removed.parent.mkdir(parents=True)
        removed.write_text("old\n", encoding="utf-8")

    done = _run(
        "chown() { :; }; sudo() { :; }\n"
        f"REPO_ROOT='{repo}' INSTALL_DIR='{server}' SERVICE_USER=gbrain\n"
        f"LOG_DIR='{tmp_path}/log' STATE_DIR='{tmp_path}/state' VAULT_ROOT='{server / vault}'\n"
        + _section("5. sync repo", "6. python venv")
    )

    assert done.returncode == 0, done.stderr
    assert note.exists(), "the upgrade deleted a note"
    assert (server / "docs" / "new.txt").exists()
    if removed:
        assert not removed.exists()


def test_admin_token_file_is_private_from_the_start(tmp_path: Path) -> None:
    install = tmp_path / "opt"
    (install / ".venv" / "bin").mkdir(parents=True)
    (install / "scripts").mkdir()
    (install / "secrets").mkdir()
    python = install / ".venv" / "bin" / "python"
    python.write_text("#!/bin/sh\n", encoding="utf-8")
    python.chmod(0o755)
    (install / "scripts" / "issue-agent-token.py").write_text("", encoding="utf-8")
    token = install / "secrets" / "admin.token"

    done = _run(
        "umask 022; chown() { :; }\n"
        # The mode while the token is being written.
        f"sudo() {{ stat -c %a '{token}' > '{tmp_path}/mode'; echo \"$*\" > '{tmp_path}/args'; echo tok; }}\n"
        f"INSTALL_DIR='{install}' SERVICE_USER=gbrain\n"
        "PG_HOST=h PG_PORT=1 PG_DATABASE=d PG_USER=u PG_PASSWORD=p\n"
        + _section("10. admin token", "11. FastEmbed")
    )

    assert done.returncode == 0, done.stderr
    assert (tmp_path / "mode").read_text(encoding="utf-8").strip() == "600"
    assert token.read_text(encoding="utf-8") == "tok\n"
    # '*' alone does not open the messages of other agents.
    issued = (tmp_path / "args").read_text(encoding="utf-8")
    assert "--agent admin --scopes * --read-scopes *,swarm-all" in issued


TOKEN = "smoke-token-that-must-stay-private"


class _FakeMcp(http.server.BaseHTTPRequestHandler):
    recall_fails = False

    def do_POST(self) -> None:  # noqa: N802 - name set by http.server
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.headers.get("Authorization") != f"Bearer {TOKEN}":
            self.send_response(401)
            self.end_headers()
            return
        if body["method"] == "tools/list":
            result: dict[str, object] = {"tools": [{"name": "recall"}]}
        else:
            result = {"content": [], "isError": type(self).recall_fails}
        payload = json.dumps({"jsonrpc": "2.0", "id": 1, "result": result})
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        self.wfile.write(f"data: {payload}\n\n".encode())

    def log_message(self, *args: object) -> None:
        return


@pytest.fixture()
def fake_mcp() -> Iterator[str]:
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _FakeMcp)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        _FakeMcp.recall_fails = False
        server.shutdown()


def _smoke(tmp_path: Path, base: str) -> tuple[subprocess.CompletedProcess[str], str]:
    """Run smoke-test.sh; also return the arguments every curl process got."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    spy = bin_dir / "curl"
    spy.write_text(
        f"#!/bin/sh\nprintf '%s\\n' \"$@\" >> '{tmp_path}/argv'\n"
        f"exec {shutil.which('curl')} \"$@\"\n",
        encoding="utf-8",
    )
    spy.chmod(0o755)
    done = subprocess.run(
        ["bash", str(REPO_ROOT / "scripts" / "smoke-test.sh")],
        env={"PATH": f"{bin_dir}:{os.environ['PATH']}", "MCP_BASE": base,
             "MCP_MEMORY_PORT": "1", "ADMIN_TOKEN": TOKEN},
        capture_output=True, encoding="utf-8", timeout=60,
    )
    return done, (tmp_path / "argv").read_text(encoding="utf-8")


def test_smoke_test_keeps_the_token_out_of_process_arguments(
    tmp_path: Path, fake_mcp: str
) -> None:
    done, argv = _smoke(tmp_path, fake_mcp)

    assert done.returncode == 0, done.stdout + done.stderr
    assert TOKEN not in argv


def test_smoke_test_fails_when_search_does_not_work(tmp_path: Path, fake_mcp: str) -> None:
    """tools/list answers even when the model cannot be used."""
    _FakeMcp.recall_fails = True

    done, _ = _smoke(tmp_path, fake_mcp)

    assert done.returncode != 0
    assert "search" in done.stderr


@pytest.mark.parametrize("writable", [False, True], ids=["root-owned", "usable"])
def test_vault_the_service_cannot_write_stops_the_install(
    tmp_path: Path, writable: bool
) -> None:
    """A search and a tool list pass without ever writing a note."""
    install, vault = tmp_path / "gbrain", tmp_path / "notes"
    install.mkdir()
    vault.mkdir(mode=0o700 if writable else 0o500)
    script = (
        'set -euo pipefail\nlog() { :; }; note() { :; }; chown() { :; }\n'
        'die() { echo "$*" >&2; exit 1; }; sudo() { shift 2; "$@"; }\n'
        f"REPO_ROOT='{install}' INSTALL_DIR='{install}' VAULT_ROOT='{vault}'\n"
        "SERVICE_USER=gbrain LOG_DIR=l STATE_DIR=s\n"
    )
    text = (REPO_ROOT / "scripts" / "install.sh").read_text(encoding="utf-8")
    step = text[text.index('note "5. sync repo'):text.index('note "6. python venv')]

    done = subprocess.run(["bash", "-c", script + step], capture_output=True, text=True)

    if writable:
        assert done.returncode == 0, done.stderr
    else:
        assert done.returncode != 0
        assert str(vault) in done.stderr and "chown" in done.stderr
