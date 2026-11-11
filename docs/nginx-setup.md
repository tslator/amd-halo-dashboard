# nginx setup runbook (Phase 4 — ahd-9cj)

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

## Ports & paths

| Thing | Value | Where it's set |
|---|---|---|
| Dashboard UI + API (nginx) | `:8081` | `listen` in `halo-dashboard.conf` |
| Halogen proxy (pre-existing, untouched) | `:8080` → `127.0.0.1:18080` | existing site file |
| Dashboard backend (Phase 2, FastAPI) | bound `127.0.0.1:8777` | `upstream` in `halo-dashboard.conf` + Phase 2 systemd unit |
| Static web root | `/srv/halo-dashboard` | `root` in `halo-dashboard.conf` |

If the Phase 2 backend lands on a different localhost port, change the
`upstream halo_dashboard_backend` block only.

## Prerequisites

- Phase 2 backend running and listening on `127.0.0.1:8777` (nginx starts
  fine without it; `/api/` returns 502 until the backend is up).
- Phase 3 static UI files deployed to `/srv/halo-dashboard`, read-only for
  nginx, e.g.:

  ```bash
  sudo install -d -o root -g root -m 755 /srv/halo-dashboard
  sudo cp -r <ui-files>/. /srv/halo-dashboard/
  sudo find /srv/halo-dashboard -type d -exec chmod 755 {} + -o -type f -exec chmod 644 {} +
  ```

## Install / update

```bash
sudo cp halo-dashboard.conf /etc/nginx/sites-available/halo-dashboard.conf
sudo ln -sf /etc/nginx/sites-available/halo-dashboard.conf /etc/nginx/sites-enabled/
sudo nginx -t && sudo systemctl reload nginx
```

`nginx -t` must pass before reload; on failure nothing changes in nginx
(edit the file, re-test). If the host has IPv6 disabled, remove the
`listen [::]:8081;` line.

## Verify

From a client machine on the LAN:

```bash
curl -I http://amd-halo.local:8081/              # 200, Cache-Control: no-cache, CSP
curl -s http://amd-halo.local:8081/api/v1/health # backend JSON, Cache-Control: no-store
```

Expected behavior when the backend is down: `/api/` → `502` (nginx front
doesn't depend on backend health); the UI shows its stale/error state.

## Rollback

```bash
sudo rm /etc/nginx/sites-enabled/halo-dashboard.conf
sudo nginx -t && sudo systemctl reload nginx
```

The Halogen proxy on `:8080` is untouched throughout.

## Notes

- API path is preserved verbatim (`/api/v1/...` reaches the backend
  unchanged, per decision 5.3).
- Cache posture: `no-store` on `/api/` (telemetry must never be cached);
  `no-cache` (revalidate) on static files because the frontend has no
  build-step fingerprinting (decision 7.3).
- CSP allows `'unsafe-inline'` for styles only — Chart.js sets inline
  styles at runtime; scripts are `'self'`-only.
- No TLS/auth. If the exposure posture ever changes (6.3), basic-auth on
  the `location /api/` block is the cheapest first step.
