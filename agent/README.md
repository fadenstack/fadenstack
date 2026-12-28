# faden_agent

`faden_agent` is the host-side execution bridge for Fadenstack node clusters.

It does not perform cluster scheduling. The backend remains authoritative for:

- desired state
- placement and routing policy
- GPU-aware filtering and load-balancing

The agent responsibilities are:

- enroll with one-time token
- maintain authenticated outbound stream
- execute node commands (Docker runtime lifecycle)
- report heartbeat, inventory, command timeline, and events

## Quick Start

1. Create token in backend admin:
   - `POST /api/admin/system/nodes/enrollment-tokens`
2. Set environment variables on node host:
   - `FADEN_NODE_AGENT_BACKEND_URL`
   - `FADEN_NODE_AGENT_ENROLLMENT_TOKEN`
   - `FADEN_NODE_AGENT_AGENT_ID`
   - `FADEN_NODE_AGENT_HOST`
3. Start service:
   - `faden-agent run` (foreground, for testing)
   - `faden-agent start` (install as systemd service)

## Commands

| Command                | Description                                                                        |
| ---------------------- | ---------------------------------------------------------------------------------- |
| `faden-agent`        | Show the configuration and a menu of what to do                                    |
| `faden-agent run`    | Run in foreground (test connectivity, Ctrl+C to stop)                              |
| `faden-agent start`  | Install and start as a systemd service (picks up `FADEN_NODE_AGENT_*` env vars) |
| `faden-agent stop`   | Stop and disable the systemd service                                               |
| `faden-agent status` | Show systemd service status                                                        |

## Environment Variables

- `FADEN_NODE_AGENT_BACKEND_URL` default `http://127.0.0.1:8000`
- `FADEN_NODE_AGENT_AGENT_ID` default `hostname`
- `FADEN_NODE_AGENT_HOST` default: this machine's address on the route to the backend, else `hostname`
- `FADEN_NODE_AGENT_ADVERTISE_HOST` default: this machine's address on the route to the backend, else `FADEN_NODE_AGENT_HOST`
- `FADEN_NODE_AGENT_ADVERTISE_SCHEME` default `http` (allowed: `http`, `https`)
- `FADEN_NODE_AGENT_ENROLLMENT_TOKEN` one-time token for initial enrollment
- `FADEN_NODE_AGENT_STATE_PATH` default `/var/lib/faden-agent/state.json` as root, `~/.local/share/faden-agent/state.json` otherwise
- `FADEN_NODE_AGENT_HEARTBEAT_INTERVAL_SEC` default `15`
- `FADEN_NODE_AGENT_INVENTORY_INTERVAL_SEC` default `60`
- `FADEN_NODE_AGENT_RECONNECT_MIN_SEC` default `2`
- `FADEN_NODE_AGENT_RECONNECT_MAX_SEC` default `30`
- `FADEN_NODE_AGENT_REQUEST_TIMEOUT_SEC` default `20`
- `FADEN_NODE_AGENT_VERIFY_TLS` default `true`
- `FADEN_NODE_AGENT_LOKI_URL` Loki push endpoint (e.g. `http://10.0.0.1:3100`). When unset, the agent asks the backend where to send logs and pushes them through the backend. Either way it collects system logs (journald on Linux, Event Log on Windows), its containers' logs and Ray Serve's logs, and pushes system logs with labels `{job="node-agent", host="<advertise host>", agent_id="...", container="node-<agent id>", level="..."}`.
- `FADEN_NODE_AGENT_LOG_BATCH_SIZE` default `100` — max log lines per collection cycle
- `FADEN_NODE_AGENT_LOG_FLUSH_INTERVAL_SEC` default `5` — seconds between log collection cycles
- `FADEN_NODE_AGENT_NATIVE_METRICS_PORT`: port of the engine metrics on a Mac with native models. Default `9468`; `0` turns it off.

**Engine metrics on port 9468.** When the node agent on a Mac runs native models, it serves the engine's Prometheus
metrics on port 9468 by default. It listens on all IPv4 and IPv6 addresses, or on 127.0.0.1 alone when the server runs on
the same Mac, and answers only `GET /metrics`, over plain HTTP. A server that sends the digest of its token when it starts
a model gets the metrics only with that token (`Authorization: Bearer`, else 401); with an earlier server there is no
sign-in. Other paths get 403, other methods 405. While no model runs, the port stays open and answers 503. It takes at
most 16 connections, 4 per address.

The metrics are the engine's counters, gauges and histograms. Their labels hold settings, the served model's name, the
handler path, finish and status reasons and the Python version. No prompt or output text appears, and no user or request
id. LoRA adapter names would appear as labels; the Mac serves no LoRA adapters today.

`FADEN_NODE_AGENT_NATIVE_METRICS_PORT=0` turns the port off, and another value moves it. The macOS application firewall
allows or blocks per app, not per source address. To let only your metrics collector reach port 9468, use a network
firewall or pf. If you do not collect these metrics, set the port to 0.

## Binary Installation (no Python required)

Pre-built standalone binaries are available on the
[GitHub Releases](https://github.com/fadenstack/fadenstack/releases) page
for Linux (x86_64 and aarch64).

### Linux

```bash
curl -fLO https://github.com/fadenstack/fadenstack/releases/download/node-agent-v0.2.1/faden-agent-linux-x86_64
sudo install -m 0755 faden-agent-linux-x86_64 /usr/local/bin/faden-agent
```

Then install the systemd service (see below) or run directly:

```bash
export FADEN_NODE_AGENT_BACKEND_URL=https://your-server
export FADEN_NODE_AGENT_ENROLLMENT_TOKEN=tok_xxx

# Test connectivity first (foreground, Ctrl+C to stop)
faden-agent run

# Once working, install as a service
faden-agent start
```

### Via CLI

```bash
faden deploy --local-node                              # on the server's own host
faden deploy --local-node --local-node-host user@gpu1  # on another host, over SSH
```

On the server's own host, the CLI auto-detects pre-built binaries in the workspace
`dist/` directories and uses them instead of cloning + setting up a Python venv.

## Systemd

A unit file template is available at:

- `deploy/systemd/faden-agent.service`
