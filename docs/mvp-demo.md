# MVP Demo Runbook (ahd-8hz)

> **Scope: dev machine only.** This runbook exercises the stack locally
> while iterating on uncommitted code. For normal use, any LAN client just
> opens the production URL — `http://amd-halo.local:8082/` — with nothing
> running locally (nginx serves the UI and proxies `/api/` same-origin;
> see `docs/nginx-setup.md`, "Client access").

Demonstrates all five v1 views (decision 1.3) end-to-end on the dev machine,
using the live Halogen at `amd-halo.local:8080` plus the degraded-mode
contract (decision 5.4). Validated 2026-11-11; raw payloads in
`docs/evidence/mvp-*.json`.

## 1. Start the backend (port 8777, localhost-only)

```bash
cd ~/projects/amd-halo-dashboard/backend
uv run uvicorn halo_dashboard.main:app \
    --host 127.0.0.1 --port 8777
```

Env knobs: `HALO_HALOGEN_BASE_URL` (default `http://amd-halo.local:8080`),
`HALO_DB_PATH`, `HALO_SAMPLE_INTERVAL_S` (default 5).

## 2. Serve the frontend (any static server; demo uses :8021)

```bash
python3 -m http.server 8021 -d frontend
```

Open <http://localhost:8021/?api=http://127.0.0.1:8777> — the `?api=`
override points the frontend's snapshot client (EventSource on
`/api/v1/stream`, with the polling endpoints as fallback) at the backend
cross-origin (CORS is permissive by design; LAN-only trust boundary,
decisions 6.1–6.3). In production nginx serves both same-origin at
`:8082` and no override is needed (`deploy/nginx/halo-dashboard.conf`).

> **Gotcha:** opening `http://localhost:8021/` *without* the `?api=`
> override makes the frontend hit same-origin `/api/v1/...` — the
> EventSource connects to `/api/v1/stream` and the polling fallback
> keeps trying the snapshot endpoints — which a bare static server
> cannot serve: expect a `404` in the `http.server` log for the stream
> (EventSource retries with its reconnect backoff) and for each polled
> endpoint. That is a missing override, not a backend failure. The page
> footer echoes the active API base (`#api-base`); here it must read
> `http://127.0.0.1:8777/api/v1`. The override is read once at page
> load, so it must stay in the URL (bookmarks included).
>
> The `?api=` cross-origin override works for EventSource too: the
> backend's CORS policy already allows `GET` from any origin, and
> `EventSource` sends no custom headers, so it is a CORS-simple request.
> To watch the raw stream from the dev machine:
> `curl -N http://127.0.0.1:8777/api/v1/stream`.

## 3. Verify the API (curl)

```bash
curl -s localhost:8777/api/v1/health
curl -s localhost:8777/api/v1/memory
curl -s localhost:8777/api/v1/inference
curl -s "localhost:8777/api/v1/memory/history?window=1h"
curl -s "localhost:8777/api/v1/inference/history?window=1h"
```

Expected: `health` → `status: ok` with both sources ok; `inference` → live
model `halogen-qwen3.8-flash-next` with versions/queue/KV data; `memory` →
unified total from `/proc/meminfo` with `model_*: null` on the dev box
(no `flash_serve` here — valid idle state, `ok: true`); history endpoints
fill at 5 s cadence within ~15 s of startup.

## 4. Degraded mode (safe — uses a mock, never touches the live runtime)

```bash
python3 -m http.server 19099 --directory . &   # stand-in for Halogen below
# (or any mock serving /health + /metrics; see docs/evidence fixtures)
HALO_HALOGEN_BASE_URL=http://127.0.0.1:19099 HALO_DB_PATH=/tmp/degraded.db \
  (cd backend && uv run uvicorn halo_dashboard.main:app \
  --host 127.0.0.1 --port 8778)
curl -s localhost:8778/api/v1/inference        # ok: true
# kill the mock, wait ~15 s:
curl -s localhost:8778/api/v1/inference        # ok: false, stale: true,
                                               # error string, LAST GOOD data
curl -s localhost:8778/api/v1/health           # status: degraded
```

The UI shows an amber "STALE — last reading …" banner and dims the panel
instead of blanking it. On the real Halo, the same state is reached by
stopping the Halogen container (`systemctl --user stop …`).

## Evidence captured (docs/evidence/)

| File | Shows |
|---|---|
| `mvp-health.json` | both sources ok |
| `mvp-memory.json` | unified total, model_* null (dev box) |
| `mvp-inference.json` | live Halogen snapshot |
| `mvp-memory-history.json`, `mvp-inference-history.json` | 5 s sampler points |
| `mvp-inference-degraded.json` | `ok:false stale:true` + last-good value + error |
| `mvp-health-degraded.json` | aggregate `degraded` |

## Tests

```bash
cd backend && uv run pytest -q   # 26 passed
```

## SSE stream smoke checklist (ahd-zml)

Manual checks for the snapshot stream — decision 8.1 keeps browser e2e
out of v1, so these run by hand against the deployed stack
(`http://amd-halo.local:8082/`, backend unit `halo-dashboard-backend`):

- [ ] Kill the backend mid-stream (`sudo systemctl stop
      halo-dashboard-backend`): the UI shows OFFLINE within the watchdog
      window, then recovers on restart.
- [ ] `sudo systemctl restart halo-dashboard-backend` mid-stream: the
      client reconnects and panels resume at the sampler cadence.
- [ ] `sudo nginx -s reload` mid-stream: the client reconnects and there
      is no buffered-event lag (events keep arriving one per tick).
- [ ] Freeze and resume a tab (suspend the browser process, then let it
      run again): on resume the panel refreshes instead of showing a
      frozen reading.
- [ ] Two concurrent tabs both stream — check
      `curl -s localhost:8777/api/v1/health | jq .sampler.subscribers`
      reads 2 while both are open.
- [ ] `curl -N http://amd-halo.local:8082/api/v1/stream` through nginx
      shows `snapshot` events at the sampler cadence (~5 s), not batched.
