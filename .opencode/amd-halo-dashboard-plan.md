# AMD Halo Dashboard — Multi-Phase Plan

Based on the design diagrams in `Client_server_communication_diagram/diagram/`
(architecture/communication flow, API & data model, deployment layout).
All diagrams are marked "PROPOSED — illustrative only"; the repo is otherwise
greenfield. Companion document: `halo-dashboard-interview.md` (Phase 0).

---

## Architecture gap analysis (missing / insufficient concerns)

### A. Metrics & data model
1. **"Memory" is underspecified for this hardware.** The AMD AI Halo
   (Ryzen AI Max+ 395) uses *unified* CPU/GPU memory. `/proc/meminfo`-style
   host RAM does not reveal NPU/GPU model allocations — arguably the
   dashboard's most important number. Diagrams mention "optional breakdown
   (e.g. model-allocated)" but name no source (`rocm-smi`, sysfs, runtime
   self-report?).
2. **No NPU/GPU utilization, power, or thermals** — the Halo's headline
   resources are absent from the data model and topology.
3. **Inference metrics source is a black box.** "Existing on host; not owned
   by dashboard" — but which runtime (Ollama, llama.cpp server, vLLM, ROCm
   stack?) and via which interface (Prometheus `/metrics`, JSON status
   endpoint, log scraping?). Biggest unresolved integration.
4. **History has no storage.** The client "Memory panel" shows "history," but
   no persistence component exists in the architecture. Retention, sampling
   interval, and storage engine are undefined.
5. **`status (idle/busy)` derivation is undefined** — request-count heuristic
   vs. runtime-reported state?

### B. API & communication design
6. **Polling vs. push.** Polling is "proposed" but undecided; no interval, no
   backoff, no behavior when the backend is slow or down. SSE/WebSocket were
   never considered.
7. **No error/degradation contract**: response shape when a collector fails or
   the runtime is down; no health endpoint; no stale-data semantics.
8. **No API versioning, timestamp format (assume ISO-8601 UTC), units
   (bytes? MiB?), or pagination for history.**
9. **Concurrency/caching**: no cache headers, ETags, or expected client count.

### C. Security & operations
10. **No authentication or authorization at all.** nginx is the sole entry
    point; as drawn, anyone who can reach the host can read operational
    telemetry. TLS is "proposed"; auth is unmentioned.
11. **No network scoping decision**: LAN-only, tunnel-only (e.g. Tailscale), or
    internet-exposed? This drives TLS/auth effort more than anything else.
12. **No logging, monitoring, or alerting plan** for the dashboard stack
    itself; no systemd restart/backoff policy; no upgrade/rollback story.
13. **No test strategy, CI, or environments** (dev vs. production on the Halo).
14. **Multi-tenancy/multi-model**: data model assumes exactly one loaded
    model; concurrent or multiple runtimes aren't handled.

### D. Frontend
15. **No UI framework, charting, or build-tooling decision**; "built web UI
    assets" implies a build step but nothing specifies it.
16. **No UX requirements**: history window length, refresh cadence, mobile
    use, dark mode, accessibility.

**Highest-risk items:** A3 (inference metrics source) and A1 (unified-memory
semantics) — everything downstream depends on them. Phase 1 spikes exist to
fail fast on these.

---

## Phase 0 — Stakeholder interview & decision record

Conduct and document the interview *before* any code (see
`halo-dashboard-interview.md`). Deliverable: `docs/decisions.md` with every
question answered or explicitly deferred. Every deferral becomes a follow-up
bead.

**Exit criteria:** all interview sections answered or deferred-with-bead.

## Phase 1 — Architecture & contract finalization
*Resolves gaps A1–A5, B6–B9.*

- Revise diagrams into a v2 set: add history/store component, health
  endpoint, error paths, concrete inference-runtime adapter box.
- Write an OpenAPI spec for `/api/v1/memory`, `/api/v1/inference`,
  `/api/v1/health` (and `/api/v1/memory/history` if history is required),
  including error schema and units.
- Spike 1: prove the memory collector works on the Halo, including
  model-allocated (unified/GPU) memory.
- Spike 2: prove the inference-metrics reader works against the real runtime.
  Both spikes are throwaway scripts, no API.
- Decide polling vs. SSE (default: polling; SSE only if sub-second refresh is
  needed).

**Exit criteria:** OpenAPI spec merged; spikes demonstrate real metric values
for RAM *and* model-allocated memory; interview decisions recorded as beads.

## Phase 2 — Backend telemetry service (MVP)

- Collector layer as separate modules (memory, inference adapter) behind
  interfaces so the runtime can be swapped.
- API per spec, bound to localhost only; health endpoint; explicit
  degraded-source responses (`{ "source": "memory", "ok": false }`).
- History store (likely SQLite) with sampler loop, retention pruning, and
  defined behavior across restarts.
- systemd unit with restart/backoff; journald logging.
- Unit tests for collectors; contract tests for endpoints.

**Exit criteria:** `curl` through nginx returns live, correct data on the
Halo; degraded mode demonstrated by killing the runtime.

## Phase 3 — Frontend dashboard (MVP)

- Scaffold per interview decision 7.3; charts with a maintained library;
  memory panel + inference panel per the data model.
- Polling client with interval per 5.1; visible staleness/error states (tie
  to error contract B7); history window per 4.1.
- Static build output deployable to the nginx web root.

**Exit criteria:** browser on a second machine shows live gauges + history
and clearly indicates failures.

## Phase 4 — nginx, security & deployment
*Resolves gaps C10–C14.*

- nginx site config: static root (read-only), `/api/` proxy to localhost
  backend, TLS per 6.2, auth per 6.3, no-store cache headers on API
  responses, CSP for the UI.
- Firewall/host-networking notes; document the exposure boundary from 6.1.
- Deploy script (or Ansible-lite); log rotation; documented rollback.

**Exit criteria:** end-to-end access from a client with the decided TLS/auth
posture; runbook exists in `docs/`.

## Phase 5 — Hardening & follow-ons (backlog-driven)

- Load sanity check (N concurrent pollers); rate limiting at nginx if
  exposed.
- Deferred items from Phase 0: SSE migration, per-model breakdown, NPU
  utilization/power tiles, alerting hooks, multi-runtime support.
- Retrospective: update diagrams to match reality; mark "as-built" vs.
  "proposed".

---

## Suggested bead breakdown

- **Phase 0:** one bead per interview section (8 beads).
- **Phase 1:** OpenAPI spec; memory-collector spike; inference-reader spike;
  revised v2 diagrams.
- **Phase 2:** memory collector module; inference adapter module; API
  endpoints; history store + sampler; systemd unit; tests.
- **Phase 3:** frontend scaffold; memory panel; inference panel; polling
  client with error/staleness states.
- **Phase 4:** nginx site config; TLS/auth setup; deploy script; runbook.
- **Phase 5:** backlog items as discovered.
