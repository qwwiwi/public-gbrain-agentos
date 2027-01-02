# systemd unit templates

Service unit templates that `scripts/install.sh` renders and installs to `/etc/systemd/system/`:

| Template | Installed name | Purpose |
|---|---|---|
| `memory-mcp.service.template` | `gbrain-memory-mcp.service` | Write-side MCP (port 8767) |
| `recall-mcp.service.template` | `gbrain-recall-mcp.service` | Read-side MCP (port 8768) |
| `swarm-mcp.service.template` | `gbrain-swarm-mcp.service` | Inter-agent event bus (port 8766) |
| `swarm-worker.service.template` | `gbrain-swarm-worker.service` | Delivers swarm messages to agents |
| `ingest-worker.service.template` | `gbrain-ingest-worker.service` | Computes search vectors for saved notes |
| `task-mcp.service.template` | `gbrain-task-mcp.service` | Task board; rendered, but not started by the installer |

## Placeholders

Templates use Jinja-style `{{NAME}}` placeholders that `install.sh` replaces via `sed`:

| Placeholder | Default | Description |
|---|---|---|
| `{{INSTALL_DIR}}` | `/opt/gbrain` | Where the repo + venv live |
| `{{SERVICE_USER}}` | `gbrain` | System user that runs the services |
| `{{ETC_DIR}}` | `/etc/gbrain` | Where `secrets.env` lives (mode 0600, owned by SERVICE_USER) |
| `{{LOG_DIR}}` | `/var/log/gbrain` | Log directory (read-writable by service) |
| `{{STATE_DIR}}` | `/var/lib/gbrain` | Mutable state and the downloaded search model |
| `{{VAULT_ROOT}}` | `/opt/gbrain/vault` | The notes |

All defaults come from `.env`. Override any of them before running `install.sh`.

## What `install.sh` does

It replaces the placeholders, writes each unit to `/etc/systemd/system/`, then enables and restarts the five services and checks that they answer. Use the installer rather than rendering the files by hand.

## Hardening notes

Five units run with a tight sandbox. The sixth, `task-mcp`, has only `NoNewPrivileges` and `PrivateTmp`:

- `NoNewPrivileges`, `ProtectSystem=strict`, `ProtectHome=yes` — minimum filesystem reach
- `ReadWritePaths` allow-list only the vault + log + state dirs (the swarm worker has no access to the vault)
- `RestrictAddressFamilies` blocks raw sockets
- `MemoryDenyWriteExecute` is left out on purpose: Python extensions need such memory when they load
- `SystemCallFilter=@system-service` deny dangerous syscalls
- `MemoryMax` caps memory: 3G for recall and the ingest worker (both load the search model, about 2 GB each), 1G for memory and swarm, 512M for the swarm worker. These are ceilings, not what the services normally use

If a service refuses to start with a syscall error, check `journalctl -u gbrain-<name>-mcp` for the offending syscall and consider whether to relax the filter or fix the upstream call.

## Verification

After install:

```bash
systemctl status gbrain-memory-mcp gbrain-recall-mcp gbrain-swarm-mcp gbrain-swarm-worker gbrain-ingest-worker
journalctl -u gbrain-memory-mcp -n 50 --no-pager
ss -tlnp | grep -E '876[5-8]'
```

You should see three sockets listening on 8766 / 8767 / 8768, all owned by `python` processes under the `gbrain` user, and 8765 (Caddy) if you installed without a domain.

## Troubleshooting

- **Service flaps on start:** check `EnvironmentFile=` path exists and is readable by the service user.
- **Permission denied on vault:** `chown -R gbrain:gbrain {{INSTALL_DIR}}/vault` and confirm `ReadWritePaths=` lists it.
- **Port in use:** another process is bound; `ss -tlnp | grep <port>` to find it.
- **Memory killed:** raise `MemoryMax=` if your dataset grew.
