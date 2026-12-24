# AMD Halo Dashboard — Decision Record (Phase 0)

Source: stakeholder interview conducted 2026-11-11 (see
`.opencode/halo-dashboard-interview.md` for full Q&A context).
Single stakeholder (sole operator). Learning project.

## System topology (decisions 7.1, 2.1)

Two machines:

- **Inference server (AMD AI Halo, Ryzen AI Max+ 395)** — Ubuntu. Runs
  **Halogen** in a podman container managed by a systemd **user** service.
  Halogen exposes an OpenAPI-compatible API and is already proxied to the
  LAN by nginx on this host. The dashboard's memory-monitoring backend is
  deployed here.
- **Dev/client machine** — Ubuntu. Development happens here (containerized
  dev environment acceptable); the same machine is the dashboard client.
  SSH access to the inference server.

The dashboard is **strictly read-only** with respect to the inference
runtime: it never starts, stops, or reloads models.

## Decisions

| # | Area | Decision |
|---|------|----------|
| 1.1 | Users | Single operator only |
| 1.2 | Goal | Learning project; "done" = live metrics end-to-end, history persisted, failure modes understood |
| 1.3 | v1 views | Memory gauge, memory history, inference throughput, inference history, model status (all five) |
| 2.1 | Runtime | Halogen (podman + systemd user service), OpenAPI-compatible, nginx-proxied on the inference server |
| 2.2 | Metrics endpoints | **Resolved (ahd-8ez)**: `GET /health` (model, busy/idle, version) + `GET /metrics` (Prometheus: throughput, KV cache, queue); see `docs/spike-2-halogen-metrics.md` |
| 2.3 | Multi-model | Single model at a time in v1; per-model breakdown is Phase 5 backlog |
| 2.4 | Lifecycle | Read-only; dashboard never controls the runtime |
| 3.1 | Memory semantics | Unified memory total **plus** model-allocated breakdown |
| 3.2 | Memory sources | **Resolved (ahd-c1o)**: `/proc/meminfo` (unified total) + engine process RSS (model allocation); Halogen self-report demoted to KV/prompt-cache detail; `rocm-smi` & cgroup stats rejected — see `docs/spike-1-memory-split.md` |
| 3.3 | Per-process attribution | Not required |
| 4.1 | History | Required in v1, 7-day retention |
| 4.2 | Sampling | 5 s interval; small loss on restart acceptable; downsample older points |
| 4.3 | Storage | SQLite (single file, retention pruning) |
| 5.1 | Transport | **Amended (ahd-zml, 2026-11-12)**: SSE for snapshot push; polling retained as automatic fallback and for history |
| 5.2 | Poll cadence | **Amended (ahd-zml, 2026-11-12)**: server-push per sampler tick; history 30 s + on window change |
| 5.3 | API conventions | `/api/v1/...`; ISO-8601 UTC timestamps; memory in bytes (UI formats units) |
| 5.4 | Error contract | Per-source result objects (`{"source": ..., "ok": ...}`); last good value served with `"stale": true` on collector failure; full schema in Phase 1 OpenAPI spec |
| 6.1 | Exposure | LAN-only; home network is the trust boundary |
| 6.2 | TLS | None — plain HTTP |
| 6.3 | Auth | None; basic-auth only if exposure posture changes |
| 6.4 | Secrets | None needed; plain config/env vars |
| 7.1 | Environment | See topology above; dashboard nginx site config **deferred → ahd-9cj** (Phase 4) |
| 7.2 | Backend | Python + FastAPI |
| 7.3 | Frontend | Vanilla JS + Chart.js; no build step; vendored library; static files under nginx |
| 7.4 | Process mgmt | systemd units; no new containers for the dashboard |
| 7.5 | Logging | stdout → journald (rotation via journald); `Restart=on-failure` with start-limit backoff |
| 7.6 | Backups | None — 7 days of telemetry is disposable |
| 7.7 | Panel layout | Panel order / span / chart height are browser-local (`localStorage` key `halo-dashboard-layout`); the backend stays strictly read-only (ahd-4g6) |
| 7.8 | Panel display modes | Each panel independently shows `graph` (history chart), `gauge` (one ring per metric + readouts) or `compact` (concentric rings + center text); mode is browser-local in the same layout key. Rings use fixed caps for scale-less metrics — temp 95 °C, power 120 W, disk 500 MB/s, prompt 4000 / generated 100 tok/s — with threshold colouring (warn/bad) as the honest signal; caps live in one `GAUGE_CAPS` table for on-device tuning (ahd-gmc) |
| 8.1 | Tests | Unit tests for collectors + API contract tests; manual smoke checklist; no browser e2e in v1 |
| 8.2 | CI | Local pre-commit + pytest only; no hosted CI |
| 8.3 | Performance | Relaxed: API p95 < 100 ms, dashboard usable < 2 s, collector overhead unmeasured |
| 8.4 | Tracking | All phases decompose into beads (`bd`) before work starts |

**Reversal note (2026-11-12, ahd-zml)** — 5.1 and 5.2 supersede the
originals, kept here for the record:

- 5.1 (2026-11-11): "HTTP polling; SSE only if sub-second refresh is ever
  needed"
- 5.2 (2026-11-11): "3 s; 1–2 concurrent clients"

Reversed for fresher on-screen data plus a push-shaped architecture at
1–2 LAN clients: one combined SSE event per sampler tick carries all
source envelopes verbatim, so panels stay mutually consistent and the
5.4 error contract carries over unchanged. History stays polled (30 s +
on window change): a 7 d window is ~1 MB/source per tick, so pushing it
is strictly worse than polling it. The polling endpoints remain
permanently — they are the frontend fallback and what tests and
monitoring use.

## Deferred items

| Bead | Item | Phase |
|------|------|-------|
| ahd-9cj | nginx site config for the dashboard (static root + `/api/` proxy alongside existing Halogen proxy) — **done**: `deploy/nginx/halo-dashboard.conf` (dashboard on `:8082`, backend upstream `127.0.0.1:8777`, web root `/srv/halo-dashboard`); runbook `docs/nginx-setup.md`. Port moved 8081→8082 at deploy time: Open WebUI binds `127.0.0.1:8081` on the server | 4 |

## Implications for later phases

- Phase 1 Spike 1 (ahd-c1o) is done — split validated on live Halo
  (`docs/spike-1-memory-split.md`): unified total from `/proc/meminfo`
  (`MemTotal − MemAvailable`), model allocation from engine process RSS;
  `rocm-smi` and cgroup/podman memory stats rejected as sources. The
  Phase 2 memory collector polls meminfo + `flash_serve` RSS locally.
- Phase 1 Spike 2 (ahd-8ez) is done — Halogen's surface is confirmed
  (`docs/spike-2-halogen-metrics.md`); the Phase 2 inference adapter polls
  `/health` + `/metrics` on the nginx-proxied base URL
  `http://amd-halo.local:8080`.
- Phase 2 backend targets deployment on the inference server as a systemd
  unit (user or system — decide in Phase 2; Halogen itself runs as a user
  service), bound to localhost; nginx on the same host fronts it.
- Phase 4 (ahd-9cj) is done: `deploy/nginx/halo-dashboard.conf` adds the
  dashboard server block on `:8082` next to the existing Halogen proxy
  (`:8080`, untouched; `:8081` is Open WebUI); no TLS/auth work needed. The
  Phase 2 systemd unit
  must bind the backend to `127.0.0.1:8777` (or the nginx `upstream`
  changes to match); Phase 3 statics deploy to `/srv/halo-dashboard`.
- Client access (verified from a LAN client 2026-11-11): the single
  production URL is `http://amd-halo.local:8082/` — nginx serves the
  statics and proxies `/api/` same-origin, so clients run nothing locally
  and the frontend's default `API_BASE = /api/v1` applies unchanged. The
  `?api=` override flow (`docs/mvp-demo.md`, `:8021` static server +
  local backend on `:8777`) is strictly for dev-machine iteration and is
  not a client access path.
