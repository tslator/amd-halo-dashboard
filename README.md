# AMD Halo Dashboard

Read-only telemetry dashboard for an AMD AI Halo (Ryzen AI Max+ 395) running
the Halogen inference server. It samples system and inference metrics on the
Halo itself, stores 7 days of history, and serves a live web dashboard over
the LAN.

The dashboard is **strictly read-only**: it never starts, stops, or reloads
models, and it adds no load beyond cheap local `procfs`/`sysfs` reads and one
Halogen poll per sampling tick.

## Screenshot

Live capture of the dashboard — all six panels, 1 h window.

![AMD Halo Dashboard](docs/screenshots/all.png)

## What it shows

| Panel | Source | Highlights |
|---|---|---|
| Memory | `/proc/meminfo` + `flash_serve` RSS + GTT | unified-memory used/total, model allocation (file-backed vs dirty), GPU-side GTT footprint, DRAM bandwidth |
| Inference | Halogen `/health` + `/metrics` | model status, tokens/sec throughput, KV-cache usage, queue depth |
| CPU | `/proc/stat`, loadavg, cpufreq | aggregate + per-core utilization, load average, core frequencies |
| Temperature | `hwmon` (k10temp, amdgpu, nvme) | CPU package, GPU edge, and SSD temperatures |
| Power | amdgpu hwmon (PPT) | SoC package power draw |
| Disk | `/sys/class/block`, mounts, `diskstats` | drive inventory, mount usage, IOPS / throughput / utilization |

Each panel shows a live gauge plus a history chart with 1h / 6h / 24h / 7d
windows (older points are downsampled to per-minute means).

Panels are user-arrangeable: drag the ⠿ grip (or focus it and press Alt+arrow)
to reorder, ⇔ toggles half/full width, and dragging the handle under a chart
resizes it. Each panel also picks its own display type with the ◎ button,
cycling graph → gauge (one ring per metric) → compact (concentric rings with
a center readout). The layout is remembered per browser (localStorage);
"reset layout" in the top bar restores the defaults. The backend stays
read-only.

### Panels

**Memory** — unified-memory used/total, model allocation, GTT footprint,
DRAM bandwidth.

![Memory panel](docs/screenshots/memory.png)

**Inference** — model status, tokens/sec throughput, KV-cache usage, queue
depth.

![Inference panel](docs/screenshots/inference.png)

**CPU** — aggregate + per-core utilization, load average, core frequencies.

![CPU panel](docs/screenshots/cpu.png)

**Temperature** — CPU package, GPU edge, and SSD temperatures.

![Temperature panel](docs/screenshots/temperature.png)

**Power** — SoC package power draw.

![Power panel](docs/screenshots/power.png)

**Disk** — drive inventory, mount usage, IOPS / throughput / utilization.

![Disk panel](docs/screenshots/disk.png)

## Architecture

![Architecture](Client_server_communication_diagram/diagram/Halo_Dashboard_Architecture.png)
(Deployment layout and API data-model diagrams sit alongside it.)

```mermaid
flowchart TB
    subgraph halo["AMD Halo — Ryzen AI Max+ 395 (Ubuntu)"]
        subgraph backend["halo-dashboard-backend — systemd unit, binds 127.0.0.1:8777"]
            direction TB
            collectors["collectors<br/>memory · inference · cpu<br/>temperature · power · disk"]
            sampler["sampler<br/>asyncio loop, per-source cadence"]
            sqlite[("SQLite<br/>7-day history, WAL,<br/>downsampled")]
            sse["SSE broadcaster<br/>one snapshot per tick"]
            collectors --> sampler
            sampler --> sqlite
            sampler --> sse
        end
        halogen["Halogen inference server<br/>podman container, systemd user service"]
        nginx["nginx :8082<br/>statics + /api/ same-origin proxy"]
        sse -->|"snapshot events"| nginx
        sqlite -->|"history queries"| nginx
        nginx -->|"/api/ proxy (127.0.0.1:8777)"| backend
        backend -->|"poll /health + /metrics"| halogen
    end
    browser["LAN client browser<br/>no local install<br/>http://amd-halo.local:8082/"]
    nginx -->|"HTTP + SSE"| browser
```

- **Backend** — Python 3.12+ / FastAPI (`backend/halo_dashboard/`). Six
  collectors each run on their own cadence (default 5 s, per-source
  overrides); the sampler owns the latest values, writes history to a
  single-file SQLite DB (WAL, retention pruning), and broadcasts one
  snapshot per tick to all SSE subscribers.
- **API** — `/api/v1/...` (REST snapshots, `*/history`, `/stream` SSE,
  `/health`), fully specified in [`docs/openapi.yaml`](docs/openapi.yaml)
  and enforced at request time via response models.
- **Error contract** — a collector failure never becomes an HTTP error:
  responses carry `{source, ok, stale, error, timestamp, data}` and serve
  the last good value with `stale: true`. Only backend-internal faults
  return 5xx.
- **Frontend** — build-step-free vanilla ES2022 + vendored Chart.js
  (`frontend/`). Prefers the SSE stream, falls back automatically to 3 s
  polling; history is polled every 30 s.
- **Deployment** — nginx on `:8082` serves the statics and proxies `/api/`
  same-origin, so clients run nothing locally. The backend binds to
  localhost only; the LAN is the trust boundary (no TLS/auth by design).
  Port map: `:8080` Halogen proxy, `:8081` Open WebUI, `:8082` dashboard,
  `127.0.0.1:8777` backend.

### Key design decisions

Condensed from [`docs/decisions.md`](docs/decisions.md) — that file is the
authoritative record.

- **Memory semantics** (spike 1): unified total = `MemTotal − MemAvailable`;
  model allocation = summed `VmRSS` of `flash_serve` processes. `rocm-smi`
  and cgroup stats were tested and rejected.
- **Transport**: SSE push per sampler tick, with polling permanently retained
  as the fallback and for history (history is too large to push).
- **Storage**: single SQLite file; 7-day retention; telemetry is disposable,
  no backups.
- **Process model**: no containers for the dashboard itself — one hardened
  systemd system unit running as an unprivileged user with a single ambient
  capability (`CAP_SYS_PTRACE`, for the engine RSS split).

## Repository layout

```
backend/            FastAPI service (halo_dashboard package + tests)
  halo_dashboard/
    main.py         app factory, routes, SSE stream
    sampler.py      per-source scheduling loop
    store.py        SQLite history (SQLModel, WAL, downsampling)
    collectors/     memory, inference, cpu, temperature, power, disk
    config.py       HALO_* environment configuration
frontend/           vanilla JS + vendored Chart.js (no build step)
deploy/             nginx site config + systemd unit
docs/               OpenAPI spec, decision record, spikes, runbooks
install.sh          curl-pipe-bash installer (root)
uninstall.sh        counterpart uninstaller
```

## Installation

On the Halo (needs `git`, `curl`, `rsync`, `nginx`, systemd, and system-wide
[`uv`](https://astral.sh/uv)):

```bash
curl -fsSL https://raw.githubusercontent.com/tslator/amd-halo-dashboard/HEAD/install.sh | sudo bash
```

Installs to `/opt/halo-dashboard` (app), `/srv/halo-dashboard` (statics),
`/var/lib/halo-dashboard` (SQLite), and sets up the `halo-dashboard-backend`
unit and nginx site. Re-running the same command is the upgrade path.
Details, pinned versions, private-repo notes, and uninstall:
[`docs/installation.md`](docs/installation.md).

## Development

```bash
# backend (from backend/)
uv sync --group dev
uv run halo-dashboard-backend            # binds 127.0.0.1:8777
```

For the frontend, serve the statics anywhere and point them at a backend:
`http://localhost:8021/?api=http://<halo>:8777`. See
[`docs/mvp-demo.md`](docs/mvp-demo.md) for the full local demo flow.

## Testing

```bash
cd backend && uv run pytest              # collector unit + API contract tests
uv run ruff check .                      # lint
node --test frontend/tests/app.test.mjs  # frontend state-machine tests
```

The OpenAPI contract is checked against the live app in
`backend/tests/test_openapi_contract.py`, so `docs/openapi.yaml` cannot drift.

## Configuration

All knobs are `HALO_*` environment variables (set in
`/etc/default/halo-dashboard` in production):

| Variable | Default | Meaning |
|---|---|---|
| `HALO_HALOGEN_BASE_URL` | `http://amd-halo.local:8080` | Halogen API base URL |
| `HALO_DB_PATH` | `backend/halo-dashboard.db` | SQLite path (`/var/lib/...` in prod) |
| `HALO_SAMPLE_INTERVAL_S` | `5` | default sampling interval |
| `HALO_SAMPLE_INTERVAL_<SOURCE>_S` | — | per-source override (inference floor: 1 s) |
| `HALO_BIND_HOST` / `HALO_BIND_PORT` | `127.0.0.1` / `8777` | backend bind address |
| `HALO_RETENTION_DAYS` | `7` | history retention |
| `HALO_STREAM_HEARTBEAT_S` / `HALO_MAX_STREAMS` | `5` / `8` | SSE tuning and cap |
| `HALO_LOG_LEVEL` | `INFO` | logging verbosity |

## Documentation

- [`docs/decisions.md`](docs/decisions.md) — stakeholder decision record (why)
- [`docs/openapi.yaml`](docs/openapi.yaml) — full API contract
- [`docs/spike-1-memory-split.md`](docs/spike-1-memory-split.md) /
  [`docs/spike-2-halogen-metrics.md`](docs/spike-2-halogen-metrics.md) — hardware validation spikes
- [`docs/installation.md`](docs/installation.md),
  [`docs/backend-deploy.md`](docs/backend-deploy.md),
  [`docs/nginx-setup.md`](docs/nginx-setup.md),
  [`docs/mvp-demo.md`](docs/mvp-demo.md) — runbooks

## Status

A single-operator learning project, tracked with
[beads](https://github.com/gastownhall/beads) (`bd`). v1 scope (five views +
history + deployment) is shipped; per-model breakdown is backlog.
