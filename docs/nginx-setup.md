# nginx setup runbook (Phase 4 — ahd-9cj)

> **Prefer the automated installer?** `docs/installation.md` installs
> this config (with backup + `nginx -t` gating) automatically. This
> runbook is the manual path.

> **Applies to: the inference server (the Halo) only**, run over SSH. Do
> **not** run these commands on the dev machine — there the whole topology
> (nginx, backend, a mock Halogen) is represented with podman containers
> instead; see `.opencode/amd-halo-dashboard-plan.md` decision 7.1
> ("containerized dev environment").

nginx site config for the dashboard on the **inference server** (the Halo,
Ubuntu, nginx already installed and already proxying Halogen on `:8080`).
Config file: `deploy/nginx/halo-dashboard.conf`.

Posture: plain HTTP, no auth, LAN-only trust boundary (decisions 6.1/6.2/6.3).
This config is additive — it does not modify the existing Halogen proxy.

## Client access (production)

This is the **only** URL LAN clients need. Open it directly in a browser —
nothing runs on the client, and no query-string override is involved:

```
http://amd-halo.local:8082/
```

nginx serves the static frontend and proxies `/api/` to the backend
same-origin, so the frontend's default `API_BASE = /api/v1` works as-is
(`frontend/app.js`). The `?api=` override and the local static-server +
uvicorn setup in `docs/mvp-demo.md` exist **only** for dev-machine
iteration on uncommitted code — they are not a client access path.

Verified from a client machine 2026-11-11: `/` → 200 and
`/api/v1/health` → `status: ok` (both sources fresh).

## Ports & paths

| Thing | Value | Where it's set |
|---|---|---|
| Dashboard UI + API (nginx) | `:8082` | `listen` in `halo-dashboard.conf` |
| Halogen proxy (pre-existing, untouched) | `:8080` → `127.0.0.1:18080` | existing site file |
| Dashboard backend (Phase 2, FastAPI) | bound `127.0.0.1:8777` | `upstream` in `halo-dashboard.conf` + Phase 2 systemd unit |
| Static web root | `/srv/halo-dashboard` | `root` in `halo-dashboard.conf` |

If the Phase 2 backend lands on a different localhost port, change the
`upstream halo_dashboard_backend` block only.

## Prerequisites

- Phase 2 backend running and listening on `127.0.0.1:8777` (nginx starts
  fine without it; `/api/` returns 502 until the backend is up).
- Phase 3 static UI files deployed to `/srv/halo-dashboard`, read-only for
  nginx. The statics are the repo's `frontend/` directory (vanilla JS +
  vendored Chart.js, no build step, decision 7.3), so it deploys verbatim.

  If the repo is not checked out on the server, copy the needed pieces from
  the dev machine first (from the repo root there):

  ```bash
  scp -o BatchMode=yes -r frontend deploy/nginx amd-halo.local:halo-deploy/
  ```

  Then, on the server, **from the directory that contains `frontend/`**
  (repo root, or `~/halo-deploy/` after the copy above):

  ```bash
  sudo install -d -o root -g root -m 755 /srv/halo-dashboard
  sudo cp -r frontend/. /srv/halo-dashboard/    # trailing /. copies contents
  sudo find /srv/halo-dashboard -type d -exec chmod 755 {} + -o -type f -exec chmod 644 {} +
  ```

## Install / update

Run from the repo root (or adjust the source path; the file lives at
`deploy/nginx/halo-dashboard.conf`):

```bash
sudo cp deploy/nginx/halo-dashboard.conf /etc/nginx/sites-available/halo-dashboard.conf
sudo ln -sf /etc/nginx/sites-available/halo-dashboard.conf /etc/nginx/sites-enabled/
sudo nginx -t && sudo systemctl reload nginx
```

`nginx -t` must pass before reload; on failure nothing changes in nginx
(edit the file, re-test). If the host has IPv6 disabled, remove the
`listen [::]:8082;` line.

> **Port note:** the dashboard originally used `:8081`, but Open WebUI on
> the server binds `127.0.0.1:8081`, which makes nginx's bind fail with
> `EADDRINUSE` on reload — silently, because nginx keeps serving its old
> config when a reload fails to bind. `:8082` is free. If a reload ever
> appears to do nothing, check `journalctl -u nginx` for bind errors and
> `ss -tlnp | grep <port>` for port squatting.

## Verify

From a client machine on the LAN:

```bash
curl -I http://amd-halo.local:8082/              # 200, Cache-Control: no-cache, CSP
curl -s http://amd-halo.local:8082/api/v1/health # backend JSON, Cache-Control: no-store
curl -N http://amd-halo.local:8082/api/v1/stream # SSE: text/event-stream, one `snapshot`
                                                 # event per ~5 s tick; Ctrl-C to stop
```

`curl -N` disables curl's own buffering so events print as they arrive.
Expect `Content-Type: text/event-stream`, an `event: snapshot` + `data:`
pair every ~5 s, and `: ping` heartbeat comment lines between ticks. If
events arrive in bursts instead of one-by-one, the SSE `location` block
didn't reload (see Install / update). If the stream returns 503, the
backend's `HALO_MAX_STREAMS` subscriber cap is reached.

Expected behavior when the backend is down: `/api/` → `502` (nginx front
doesn't depend on backend health); the UI shows its stale/error state.

> Use `curl -s` (GET), not `curl -I` (HEAD), for `/api/` endpoints: the
> FastAPI backend answers 405 Method Not Allowed on HEAD. Static files
> accept HEAD.

## Rollback

```bash
sudo rm /etc/nginx/sites-enabled/halo-dashboard.conf
sudo nginx -t && sudo systemctl reload nginx
```

The Halogen proxy on `:8080` is untouched throughout.

## Notes

- API path is preserved verbatim (`/api/v1/...` reaches the backend
  unchanged, per decision 5.3).
- **SSE stream (`/api/v1/stream`, ahd-zml):** served by a dedicated
  exact-match `location = /api/v1/stream` block, *not* the generic
  `/api/` one. The generic block's `proxy_read_timeout 10s` would 504 any
  stream idle past 10 s, and nginx buffers proxied responses by default,
  which batches SSE events so the UI looks frozen. The SSE block sets
  `proxy_buffering off`, `proxy_cache off`, and 3600 s send/read timeouts;
  the backend's heartbeat comments (`HALO_STREAM_HEARTBEAT_S`) keep bytes
  flowing between 5 s ticks. Because `add_header` does not inherit into a
  location that declares its own, the `no-store` / `nosniff` / CSP header
  trio is repeated in that block — keep the two in sync if either changes.
  Rollback of the SSE transport is frontend + this file only; the polling
  endpoints stay (decision 5.1 as amended).
- Cache posture: `no-store` on `/api/` (telemetry must never be cached);
  `no-cache` (revalidate) on static files because the frontend has no
  build-step fingerprinting (decision 7.3).
- CSP allows `'unsafe-inline'` for styles only — Chart.js sets inline
  styles at runtime; scripts are `'self'`-only.
- No TLS/auth. If the exposure posture ever changes (6.3), basic-auth on
  the `location /api/` block is the cheapest first step.
