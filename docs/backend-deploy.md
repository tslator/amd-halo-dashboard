# Backend deployment runbook (bead ahd-clp)

> **Prefer the automated installer?** See `docs/installation.md`
> (`curl ... | sudo bash`). This runbook is the manual path and the
> reference for what the installer does.

The Phase 2 backend is a Python 3 + FastAPI service (decision 7.2) that
collects memory + Halogen inference metrics, samples them every 5 s into
SQLite (decision 4.x), and serves `docs/openapi.yaml` on
`127.0.0.1:8777`. nginx (`:8082`) is the LAN front door
(`deploy/nginx/halo-dashboard.conf`); the backend itself never binds a
public interface. LAN-only, plain HTTP, no auth (decisions 6.1–6.3).

## 1. Install (on the inference server, `amd-halo.local`)

```bash
sudo mkdir -p /opt/halo-dashboard
sudo chown "$USER" /opt/halo-dashboard
# Get the repo into /opt/halo-dashboard, either:
#   A) clone on the Halo:
git clone <repo-url> /opt/halo-dashboard
#   B) or copy from the dev machine (run there, not over SSH):
#   rsync -a --exclude .git --exclude .venv ./ amd-halo.local:/opt/halo-dashboard/
cd /opt/halo-dashboard
uv sync --no-dev --project backend   # creates backend/.venv from backend/uv.lock
# Optional, only needed to run the tests in section 6:
uv sync --project backend            # includes the dev group (pytest)
```

Requires [uv](https://docs.astral.sh/uv/) (`curl -LsSf
https://astral.sh/uv/install.sh | sh` installs to `~/.local/bin`) and
Python 3.12+ (developed on 3.14; uv can also fetch a managed
interpreter via `uv python install 3.12`). No other system deps — the
store uses stdlib `sqlite3`, the metrics parser is hand-rolled (no
prometheus lib). Dependencies are declared in
`backend/pyproject.toml` and pinned in `backend/uv.lock`.

## 2. Configuration (env vars, decision 6.4)

| Variable | Default | Meaning |
|---|---|---|
| `HALO_HALOGEN_BASE_URL` | `http://amd-halo.local:8080` | Halogen proxy base URL |
| `HALO_DB_PATH` | `backend/halo-dashboard.db` | SQLite history file (relative paths resolve against the repo root, not the working directory) |
| `HALO_SAMPLE_INTERVAL_S` | `5` | sampler interval (decision 4.2) |
| `HALO_BIND_HOST` / `HALO_BIND_PORT` | `127.0.0.1` / `8777` | bind address (nginx upstream) |
| `HALO_RETENTION_DAYS` | `7` | history retention (decision 4.1) |
| `HALO_LOG_LEVEL` | `INFO` | `DEBUG`/`INFO`/`WARNING`/`ERROR`; collector degradations log at WARNING, recoveries at INFO |
| `HALO_STREAM_HEARTBEAT_S` | `5.0` | seconds between SSE heartbeat comment lines (`: ping <iso>`) on `/api/v1/stream` between sampler ticks; keeps proxies from idling the connection (ahd-zml) |
| `HALO_MAX_STREAMS` | `8` | concurrent SSE subscribers allowed on `/api/v1/stream`; over the cap, new streams get HTTP 503 + `Retry-After` (ahd-zml) |

A malformed value fails at startup and names the variable
(`HALO_BIND_PORT='87aa' is not an integer port`) instead of raising a bare
`ValueError` from `float()` (ahd-2zr.9).

For systemd, put overrides in `/etc/default/halo-dashboard`
(`KEY=value` lines, `root:root` 644; the unit loads it via
`EnvironmentFile=-`). The unit's built-in defaults are assigned *before*
the env file, so every variable above can be overridden there.

## 3. Manual run (foreground, for smoke testing)

```bash
cd /opt/halo-dashboard/backend
uv run halo-dashboard-backend        # binds HALO_BIND_HOST:HALO_BIND_PORT
```

The console script is the same entrypoint systemd runs, so the env vars
above take effect. `uv run uvicorn halo_dashboard.main:app --host ... --port
...` still works, but the CLI flags win over `HALO_BIND_*` — prefer the
script (ahd-2zr.7).

## 4. systemd install

```bash
sudo useradd --system --home /var/lib/halo-dashboard --shell /usr/sbin/nologin halo-dashboard
sudo cp deploy/systemd/halo-dashboard-backend.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now halo-dashboard-backend
systemctl status halo-dashboard-backend
journalctl -u halo-dashboard-backend -f        # logs (stdout -> journald)
```

The unit is a **system** unit because the dashboard is shared
infrastructure: it runs under its own uid, decoupled from the operator's
login account (survives account lock/rename/home changes and
user-manager churn) and unable to read the operator's files; logs go to
the system journal. Boot-time start is *not* the reason — the operator
has linger enabled, so a user unit would also start at boot. The app is
unprivileged except for one capability: `AmbientCapabilities=CAP_SYS_PTRACE`
lets it open the engine's `/proc/<pid>/smaps_rollup` (that open requires
ptrace-read access per `proc(5)`, and the engine runs as the operator's
uid while the unit runs as `halo-dashboard`). Without it the file-backed /
anonymous RSS split fails with EPERM and the API reports the reason in
`model_split_error` instead of silently returning nulls. Everything else —
`/proc/meminfo`, `/proc/<pid>/status`, `pgrep` — works without root, and
root is only needed to install and manage the unit. Halogen
itself stays a user service. Restart policy: `Restart=on-failure` with
`RestartSec=2` and a start-limit backoff (5 starts / 60 s, then failed
until `systemctl reset-failed`) per decision 7.5.

## 5. Smoke checks

```bash
curl -s localhost:8777/api/v1/health | python3 -m json.tool
curl -s localhost:8777/api/v1/memory | python3 -m json.tool
curl -s localhost:8777/api/v1/inference | python3 -m json.tool
curl -s 'localhost:8777/api/v1/memory/history?window=1h' | python3 -m json.tool
curl -s 'localhost:8777/api/v1/inference/history?window=1h' | python3 -m json.tool
# through nginx once Phase 4 is deployed:
curl -s localhost:8082/api/v1/health
# from any LAN client (nothing needs to run on the client):
curl -s http://amd-halo.local:8082/api/v1/health
# SSE snapshot stream through nginx (-N disables curl's buffering; Ctrl-C
# after a few events — the connection is long-lived by design):
curl -N http://amd-halo.local:8082/api/v1/stream
```

Expectations:

- `/api/v1/health` → `{"status":"ok",...}` when both sources are fresh.
- `/api/v1/inference` → live Halogen data (`model`, `slots`, KV ratio…).
- `/api/v1/memory` → `total_bytes` ≈ 131 GB on the Halo; `model_*` null
  while `flash_serve` is down (valid idle state), populated when up.
  With an engine loaded and the unit's `CAP_SYS_PTRACE` in place,
  `model_file_backed_bytes` (weights, mmap'd) and `model_anonymous_bytes`
  (KV pool + prompt cache + runtime) are non-null — spike 1 measured
  ≈ 82 GB + ≈ 4.4 GB of an ≈ 86 GB RSS. If they are null while
  `model_allocated_bytes` is not, `model_split_error` names the reason
  (EPERM ⇒ the unit lost `CAP_SYS_PTRACE`); the UI shows it under the split
  instead of a bare em-dash.
- History endpoints fill with points after ~10 s of runtime;
  `window=bad` returns HTTP 422.
- `/api/v1/stream` (through nginx) → `Content-Type: text/event-stream`,
  one `event: snapshot` + `data:` JSON per ~5 s sampler tick, `: ping`
  heartbeats between ticks, arriving one-by-one (not batched — batched
  events mean nginx is buffering; check the SSE `location` block in
  `deploy/nginx/halo-dashboard.conf`). With more than `HALO_MAX_STREAMS`
  subscribers attached, new connections get 503 + `Retry-After`.
- Degraded mode: stop Halogen → `/api/v1/inference` keeps serving the
  last good value with `"ok": false, "stale": true, "error": "..."` and
  HTTP **200** (decision 5.4).

## 6. Tests

`pytest` is a dev-group dependency (`backend/pyproject.toml`); run
`uv sync --project backend` (section 1) before running:

```bash
cd backend && uv run pytest -q
```

## 7. Data / maintenance

- History is a single SQLite file at `HALO_DB_PATH` (WAL mode); it
  survives restarts by reopening. Pruning (>7 d) runs in-process hourly-ish.
- No backups (decision 7.6). To reset history: stop the service, delete
  the `.db`/`.db-wal`/`.db-shm` files, start again.

## 8. Deploy log

- 2026-11-11: first production deploy to `amd-halo.local` per sections
  1–6. All steps passed (26/26 tests) after installing
  `backend/requirements-dev.txt` into the service venv. Service
  `halo-dashboard-backend` enabled and running; SQLite at
  `/var/lib/halo-dashboard/halo-dashboard.db`.
- 2026-11-11: production client path verified from a LAN client — the
  browser loads `http://amd-halo.local:8082/` with nothing running on the
  client; `/api/v1/*` is served same-origin through nginx (`/` → 200,
  `health` → `status: ok`). The local `:8021` static server + `?api=`
  override flow (`docs/mvp-demo.md`) is dev-machine-only and not a client
  access path.
