# Caddy gateway

`Caddyfile.template` is a path-based reverse proxy that fronts the MCP services with TLS:

```
mcp.<your-domain>/memory/*  → 127.0.0.1:8767
mcp.<your-domain>/recall/*  → 127.0.0.1:8768
mcp.<your-domain>/swarm/*   → 127.0.0.1:8766
mcp.<your-domain>/task/*    → 127.0.0.1:8769
```

The `/memory`, `/recall`, `/swarm` and `/task` prefixes are stripped before the request reaches a service. The task service is not started by the installer: see [task-mcp-integration.md](../docs/task-mcp-integration.md).

## Prerequisites

1. **DNS A record.** `mcp.<your-domain>` must resolve to your VPS public IP.
2. **Port 80 reachable.** Let's Encrypt uses HTTP-01 challenge by default. Open port 80 in your firewall (`ufw allow 80/tcp`) and any cloud provider security group.
3. **Port 443 reachable.** Open for HTTPS traffic.
4. **No CDN proxy in front.** If you use Cloudflare, set the DNS record to **DNS-only** (grey cloud). CDN proxies buffer SSE, which breaks MCP streamable-http transport. If you want DDoS protection, do it at the firewall layer or use a CDN with confirmed unbuffered streaming support.

## Installation

`scripts/install.sh` handles rendering and installation automatically when you set `DOMAIN` and `ACME_EMAIL` in `.env`. If you prefer to do it manually:

```bash
export DOMAIN=mcp.example.com   # the full host name of the gateway
export ACME_EMAIL=you@example.com
envsubst < caddy/Caddyfile.template | sudo tee /etc/caddy/Caddyfile.d/gbrain.caddy
sudo systemctl reload caddy
```

Verify the cert was issued:

```bash
sudo journalctl -u caddy -n 50 --no-pager | grep -i 'certificate obtained'
curl -fsS https://$DOMAIN/  # should return "gbrain MCP gateway"
```

## Without a domain

Leave `DOMAIN` and `ACME_EMAIL` empty. `scripts/install.sh` then renders the same routes on `127.0.0.1:8765` of the server, without TLS. It also removes the welcome page the Caddy package serves on port 80 (the original file is kept as `/etc/caddy/Caddyfile.dist`, or with a number at the end if that name is taken), so nothing is exposed to the network. A `Caddyfile` you have edited is left as it is: what it publishes stays public. From your computer, open a tunnel and keep it running while agents work:

```bash
ssh -N -L 8765:127.0.0.1:8765 <user>@<server>
```

Then use `http://127.0.0.1:8765` as the MCP host: `.mcp.json` gets `http://127.0.0.1:8765/memory/mcp` and so on. Over Tailscale it is the same command with the server's Tailscale address as `<server>`.

## Logging

Access logs land in `/var/log/caddy/gbrain.access.log` as JSON, with 50 MB rotation and 7-file retention. Tail them with:

```bash
sudo tail -f /var/log/caddy/gbrain.access.log | jq .
```

## SSE / streamable-http note

The `flush_interval -1` directive tells Caddy to flush every byte as it arrives from the upstream. Without this, MCP `tools/list` calls over `Accept: text/event-stream` will hang until the response is large enough to flush a buffer. The placeholder Caddy config sets this on every route.
