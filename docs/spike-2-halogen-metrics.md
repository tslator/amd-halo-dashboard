# Spike 2 — Halogen metrics endpoints (ahd-8ez)

Verified against the live Halogen instance on the inference server
(`ghcr.io/peonist-ai/halogen-flash-server:latest`, API/engine 0.20.1),
reached through the existing nginx proxy at `http://amd-halo.local:8080`
(`proxy_pass http://127.0.0.1:18080`, container `halogen-vision-server`).
Date of verification: 2026-11-11. Raw payloads in `docs/evidence/`.

## Live endpoint surface

`GET /openapi.json` (OpenAPI 3.1, title `halogen` v0.1.0) declares:

| Endpoint | Purpose (live-verified) |
|---|---|
| `GET /health` | JSON status incl. loaded model + busy/idle state |
| `GET /metrics` | Prometheus text format (`# HELP`/`# TYPE`) |
| `GET /v1/models` | OpenAI-compatible model list |
| `GET /props` | llama.cpp-style props (model alias, slots, chat template) |
| `GET /slots` | Per-slot info (`id`, `n_ctx`) |
| `GET /halogen/handles` | Handle/cache registry (`handles`, `cap`, `ttl_s`) |
| `GET /cache` | Cache counters |
| `GET /api/hello`, `POST /tokenize`, `POST /detokenize` | misc |
| `POST /v1/{chat/completions,completions,messages,messages/count_tokens,responses}` | inference |

Caveat: every response schema in the OpenAPI document is an empty `{}` —
the document enumerates paths but defines **no** payload schemas, so the
adapter must be written against the observed payloads (evidence files),
not the spec.

## Answers to the spike questions

### 1. Inference throughput — `GET /metrics`

Prometheus exposition format. Relevant series:

- `llamacpp:prompt_tokens_seconds` (gauge) — avg prompt throughput t/s,
  **measured since the last scrape**.
- `llamacpp:predicted_tokens_seconds` (gauge) — avg generation throughput
  t/s, same since-last-scrape caveat.
- Counters for delta-based rates: `llamacpp:prompt_tokens_total`,
  `llamacpp:tokens_predicted_total`, `halogen:requests_total`,
  `halogen:prompt_tokens_cached_total`, `halogen:draft_tokens_total`,
  `halogen:draft_tokens_accepted_total`.
- KV cache: `llamacpp:kv_cache_tokens`, `llamacpp:kv_cache_usage_ratio`
  (useful for Phase 3 memory work).
- `halogen:build_info{version,engine_version,model}` — version + model id.

**Adapter guidance:** because the throughput gauges reset per scrape, the
collector must scrape `/metrics` at a fixed interval (gauge values then
equal the average over that interval) or compute rates from the `_total`
counters itself. Recommend fixed-interval scrape + counter deltas for
robustness.

### 2. Loaded model

Available from four sources (all agree live):

- `GET /health` → `"model": "halogen-qwen3.8-flash-next"` (simplest).
- `GET /v1/models` → OpenAI list with `max_model_len`, `context_length`,
  `architecture.input_modalities`, token caps.
- `GET /props` → `model_alias`, `total_slots`, default generation settings.
- `GET /metrics` → `halogen:build_info` model label.

Single-model server: `/v1/models` returns exactly one entry. Recommend
`/health` for the adapter (one call also yields busy state + version).

### 3. Idle/busy state — `GET /health`

**Corrected 2026-11-12 (ahd-13y): do not use the `busy` field.** Measured on
0.20.1 over two real requests (53.2 s and 45.1 s, `max_tokens=4000`),
`busy` stayed `false` in 136/136 samples while `in_flight` was 1 in 82 of
them and `llamacpp:requests_processing` agreed. Use `in_flight` / `queued`
(or `busy_for_s`, which tracks correctly).

Dedicated fields, no inference needed:

```json
{"status":"ok","model":"halogen-qwen3.8-flash-next","busy":false,
 "slots":4,"in_flight":0,"queued":0,"busy_for_s":0,"longest_wait_s":0.0,
 "context":262144,"version":{"api":"0.20.1","engine":"0.20.1","match":true},
 "engine":{"responds":true,"probe_s":1.001}}
```

Corroborated in `/metrics`: `llamacpp:requests_processing`,
`llamacpp:requests_deferred`, `halogen:engine_up` (gauge),
`halogen:busy_for_seconds`, `halogen:queue_wait_longest_seconds`,
`halogen:queue_gave_up_total`.

Note: `/health` runs a capability probe (`engine.probe_s` ≈ 1 s), so it is
not free — poll it at a modest rate (e.g. every 5–10 s), not sub-second.

## Impact on Phase 2 inference adapter design (unblocked)

- One poll loop: `GET /health` (state, model, version) + `GET /metrics`
  (throughput, KV cache, queue) covers all dashboard inference needs.
- `/metrics` is Prometheus text — parse with a small line parser; no
  official JSON variant.
- No auth on the proxied surface (per decisions 6.2/6.3); base URL
  `http://amd-halo.local:8080`, container binds `127.0.0.1:18080` so the
  proxy is the only path from the LAN.
- Throughput semantics ("since last scrape") mandate a fixed scrape
  interval in the collector contract; document the interval in the
  Phase 1 OpenAPI spec for `/api/v1/inference`.
