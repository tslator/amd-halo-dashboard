# AMD Halo Dashboard — Phase 0 Stakeholder Interview

Purpose: resolve the open architecture/design questions before any code is
written. Record an answer (or an explicit "deferred → bead") for every
question. Final answers are transcribed into `docs/decisions.md`.

Status legend: `[ ]` unanswered · `[x]` answered · `[D]` deferred (bead ID)

Interview conducted 2026-11-11 with the sole stakeholder (single operator).

---

## 1. Purpose & scope

- [x] **1.1** Who are the users — just you, a household LAN, a team?
- [x] **1.2** Is this a learning project, a production-usable tool, or both?
      What does "done" look like?
- [x] **1.3** Which views are must-have for v1: memory gauge, memory history,
      inference throughput, inference history, model status?

Answer:

- **1.1** Just me — single operator. No multi-user concerns.
- **1.2** Learning project. "Done" = the architecture works end to end: live
  metrics from the Halo in a browser, history persisted, failure modes
  understood. Production-grade polish is optional.
- **1.3** All five views are must-have for v1: memory gauge (current), memory
  history chart, inference throughput (current), inference history chart,
  model status.

## 2. The inference runtime (biggest unknown)

- [x] **2.1** Which runtime(s) will run on the Halo — Ollama, llama.cpp
      server, LM Studio, vLLM, AMD's ROCm stack, other?
- [D] **2.2** What metrics endpoints does it actually expose (Prometheus
      metrics? `/api/tags`? none)? → ahd-8ez (confirm in Phase 1 Spike 2)
- [x] **2.3** Can multiple models be loaded concurrently? Must the dashboard
      show per-model breakdown?
- [x] **2.4** Who "owns" the runtime lifecycle — will the dashboard ever need
      to start/stop models, or strictly read-only?

Answer:

- **2.1** **Halogen**, running on the inference server (the Halo) as a
  **systemd user service inside a podman container**. It exposes an
  **OpenAPI-compatible** API and is **already exposed to the LAN via an nginx
  proxy on the inference server**. The dashboard consumes Halogen through
  that existing surface; it does not own or reconfigure it.
- **2.2** Halogen's OpenAPI document defines the available endpoints, but the
  exact metrics surface (throughput, loaded model, idle/busy state) must be
  verified against the live service in **Phase 1 Spike 2**. Deferred →
  ahd-8ez.
- **2.3** Single model at a time in v1. Per-model breakdown deferred to the
  Phase 5 backlog.
- **2.4** Strictly read-only. The dashboard never starts, stops, or reloads
  models.

## 3. Memory semantics

- [x] **3.1** Should "memory" mean host RAM, unified/GPU-allocated memory, or
      both with a breakdown?
- [x] **3.2** Which source is authoritative for NPU/GPU allocations on this
      platform (`rocm-smi`, sysfs, runtime self-report)?
- [x] **3.3** Is per-process attribution required?

Answer:

- **3.1** Both, with a breakdown: total unified memory used/available plus a
  split line for what the runtime reports as model-allocated.
- **3.2** Runtime self-report (Halogen) for model allocations, combined with
  `/proc/meminfo` for the system view. `rocm-smi`/sysfs are fallbacks only if
  they prove more reliable in Phase 1 Spike 1.
- **3.3** Not required. System-wide totals are sufficient for v1.

## 4. History & storage

- [x] **4.1** Is history required in v1? For how long (24h / 7d / 30d)?
- [x] **4.2** Sampling interval and acceptable data loss on restart?
- [x] **4.3** Storage preference: SQLite, flat files, or none (in-RAM ring
      buffer only)?

Answer:

- **4.1** Yes, 7 days of history.
- **4.2** 5 s sampling interval; losing a few seconds of samples on restart
  is acceptable. Older points may be downsampled to keep the DB small.
- **4.3** SQLite (single file, retention pruning, trivial to inspect).

## 5. Transport & API

- [x] **5.1** Polling vs. SSE/WebSocket — acceptable to start with polling
      (e.g. 2–5 s) and revisit?
- [x] **5.2** Polling interval and expected concurrent clients?
- [x] **5.3** API versioning scheme (`/api/v1/...`)? Timestamp format and
      memory units?
- [x] **5.4** Error contract: what shape do failures take; is stale data
      served with a `stale: true` flag?

Answer:

- **5.1** Polling. Revisit SSE only if sub-second refresh is ever needed.
- **5.2** 3 s poll interval; 1–2 concurrent clients (effectively one browser
  tab).
- **5.3** `/api/v1/...` paths; ISO-8601 UTC timestamps; memory reported in
  bytes (UI formats MiB/GiB).
- **5.4** Graceful degradation: per-source result objects
  (`{"source": "memory", "ok": false, ...}`); when a collector fails, the
  last good value is served with `"stale": true`. Full schema in the Phase 1
  OpenAPI spec.

## 6. Security & exposure

- [x] **6.1** Network exposure: LAN-only, VPN/tunnel, or public?
- [x] **6.2** Is TLS required (self-signed + pinned, Let's Encrypt, or
      tunnel-provided)?
- [x] **6.3** Is authentication needed (none / nginx basic-auth / OIDC)?
- [x] **6.4** Any secrets/config management expectations?

Answer:

- **6.1** LAN-only. The trust boundary is the home network.
- **6.2** No TLS — plain HTTP on the LAN. Revisit only if exposure changes.
- **6.3** None. Read-only telemetry on a trusted LAN; nginx basic-auth can be
  added later if the posture changes.
- **6.4** No secrets exist in this design. Plain config file / env vars.

## 7. Deployment & operations

- [x] **7.1** OS/distro on the Halo; is nginx already installed or new?
- [x] **7.2** Backend language/runtime preference — Python (FastAPI/Flask),
      Go, Node? Any constraint from the AMD stack?
- [x] **7.3** Frontend preference — React/Vue/Svelte with a build, or vanilla
      JS + a charting lib (honest minimal option)?
- [x] **7.4** systemd units acceptable? Containers ever, or bare host?
- [x] **7.5** Logging destination and log-rotation expectations; restart
      policy?
- [x] **7.6** Backup expectations for the history store?

Answer:

- **7.1** Two machines:
  - **Inference server (the Halo)** — Ubuntu, nginx already installed and
    already proxying Halogen. The memory-monitoring backend is deployed here.
  - **Development/client machine** — Ubuntu; development happens here (a
    container is acceptable for the dev environment) and the same machine
    acts as the dashboard client. The inference server is reachable via SSH
    from the dev machine.
  - nginx configuration for the dashboard itself is **deferred to the
    deployment phase** → ahd-9cj.
- **7.2** Python + FastAPI.
- **7.3** Vanilla JS + Chart.js — no build step; vendored chart library;
  static files served by nginx.
- **7.4** systemd units acceptable; no new containers for the dashboard
  (Halogen keeps its existing podman container).
- **7.5** stdout → journald (journald handles rotation); `Restart=on-failure`
  with start-limit backoff.
- **7.6** No backups. 7 days of telemetry is disposable.

## 8. Quality & process

- [x] **8.1** Minimum test coverage (unit for collectors/API contract, e2e
      smoke)?
- [x] **8.2** CI expectations (local pre-commit vs. GitHub Actions)?
- [x] **8.3** Performance targets: API latency, dashboard load time, max
      polling overhead?
- [x] **8.4** Tracking process: this repo uses beads (`bd`) — confirm all
      phases decompose into beads.

Answer:

- **8.1** Unit tests for collectors + contract tests for API responses; a
  manual smoke checklist for end-to-end. No automated browser e2e in v1.
- **8.2** Local pre-commit hooks + pytest only. No CI infrastructure.
- **8.3** Relaxed targets: API p95 < 100 ms, dashboard usable in < 2 s,
  collector overhead unmeasured (3 s poll on one host is trivial load).
- **8.4** Confirmed — every phase decomposes into beads before it starts.

---

## Deferred items

| # | Item | Bead | Notes |
|---|------|------|-------|
| 2.2 | Confirm Halogen's actual metrics endpoints (throughput, loaded model, idle/busy) | ahd-8ez | Phase 1 Spike 2 against the live Halogen OpenAPI surface on the inference server |
| 7.1 | nginx site config for the dashboard (static root + `/api/` proxy) | ahd-9cj | Deferred to Phase 4 deployment; nginx already exists on the inference server and already proxies Halogen |

## Decision summary (transcribed to docs/decisions.md)

| Question | Decision |
|----------|----------|
| 1.1 Users | Single operator |
| 1.2 Goal | Learning project; done = working end-to-end architecture |
| 1.3 v1 views | All five (gauge, memory history, throughput, inference history, model status) |
| 2.1 Runtime | Halogen in podman (systemd user service) on the Halo; OpenAPI-compatible; nginx-proxied |
| 2.2 Metrics endpoints | Deferred → ahd-8ez (Spike 2) |
| 2.3 Multi-model | Single model in v1; per-model breakdown deferred |
| 2.4 Lifecycle | Strictly read-only |
| 3.1 Memory meaning | Both, with model-allocated breakdown |
| 3.2 Authoritative source | Halogen self-report + /proc/meminfo; rocm-smi/sysfs fallback |
| 3.3 Per-process | Not required |
| 4.1 History | Yes, 7 days |
| 4.2 Sampling | 5 s; small restart loss acceptable; downsample old data |
| 4.3 Storage | SQLite |
| 5.1 Transport | Polling; SSE revisit later |
| 5.2 Poll cadence | 3 s, 1–2 clients |
| 5.3 Conventions | /api/v1, ISO-8601 UTC, bytes |
| 5.4 Errors | Per-source degraded responses + stale flag |
| 6.1 Exposure | LAN-only |
| 6.2 TLS | None (HTTP) |
| 6.3 Auth | None |
| 6.4 Secrets | None needed |
| 7.1 Environment | Halo (Ubuntu, nginx, Halogen) + dev/client Ubuntu machine; nginx config deferred → ahd-9cj |
| 7.2 Backend | Python + FastAPI |
| 7.3 Frontend | Vanilla JS + Chart.js, no build step |
| 7.4 Process mgmt | systemd units; no new containers |
| 7.5 Logging | journald; Restart=on-failure with backoff |
| 7.6 Backups | None |
| 8.1 Tests | Unit + API contract; manual smoke |
| 8.2 CI | Local pre-commit only |
| 8.3 Perf | Relaxed (API p95 < 100 ms, load < 2 s) |
| 8.4 Tracking | All phases decompose into beads |
