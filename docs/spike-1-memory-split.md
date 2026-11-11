# Spike 1 — Unified-memory split on Halo hardware (ahd-c1o)

Executed 2026-11-11 on the live inference server (`amd-halo.local`, Ryzen AI
Max+ 395, 125 GiB unified memory, Ubuntu). Halogen runs in podman container
`halogen-vision-server` (user 1002); the engine process is `flash_serve`,
the API frontend is `python3 /halogen/tools/serve_api.py`. Raw samples in
`docs/evidence/spike1-*`.

Goal (decisions 3.1/3.2): pick the authoritative source for the **unified
memory total** and the **model-allocated breakdown**, and validate or reject
the candidate fallbacks (`/proc/meminfo`, Halogen self-report, `rocm-smi`).

## Method

Sampled all candidate sources simultaneously in two states:

- **Idle** — engine up, model loaded, no requests in flight.
- **Loaded** — during a 1,200-token chat completion (~64 tok/s decode,
  `in_flight: 1`), sampled ~4 s after request start.

## Source-by-source findings

### 1. `/proc/meminfo` — ✅ authoritative for the unified total

| Field | Idle | Loaded |
|---|---|---|
| `MemTotal` | 131,166,072 kB | 131,166,072 kB |
| `MemFree` | 2,756,436 kB | 2,552,916 kB |
| `MemAvailable` | 92,997,288 kB | 92,980,624 kB |
| `Cached` | 92,157,976 kB | 92,344,668 kB |
| `SwapTotal` | 0 | 0 |

- **Total** = `MemTotal` (131.2 GB). **Used** must be computed as
  `MemTotal − MemAvailable`, *not* `MemTotal − MemFree`: ~92 GB sits in
  reclaimable page cache (the mmap'd model files), so `MemFree` alone reads
  as "98 % full" while the machine has ~93 GB available.
- No swap, no hugetlb (`Hugetlb: 0`), so no extra terms are needed.

### 2. Engine process RSS — ✅ authoritative for model allocation

`flash_serve` (host-visible despite podman; find via `pgrep -x flash_serve`):

| Measure | Idle | Loaded |
|---|---|---|
| `VmRSS` | 86,301,788 kB | 86,389,416 kB |
| `smaps_rollup` `Private_Clean` (file-backed mmap) | 81,888,932 kB | — |
| `smaps_rollup` `Private_Dirty` + `Anonymous` | ~4.4 GB | — |

- RSS ≈ 86.3 GB decomposes into **~82 GB file-backed pages** (the mmap'd
  checkpoints: `qwen38-flash-next-v2.hgn` 63.6 GB + vision tower 0.9 GB +
  ~17 GB resident of the 48.8 GB ngram table) and **~4.4 GB anonymous**
  (KV pool + prompt cache + runtime).
  > **Correction (ahd-3uj, 2026-11-11):** the `Private_Dirty + Anonymous`
  > formula above double-counts — `Anonymous` pages are private *and* dirty,
  > so they are already inside `Private_Dirty`. The collector now splits
  > clean-vs-dirty across all four smaps fields: weights = `Private_Clean` +
  > `Shared_Clean`, KV/runtime = `Private_Dirty` + `Shared_Dirty`, so the two
  > rows sum to `Rss` exactly (live loaded engine: 80.6 + 4.1 = 84.8 GiB,
  > with `Anonymous` 3.2 GiB inside the 4.1).
- The API frontend `python3 serve_api.py` adds only ~550 MB; sum all
  processes in the container's cgroup `cgroup.procs` if a fuller footprint
  is wanted.
- Caveat: file-backed RSS is a **floor, not a ceiling** — the ngram table is
  only partially resident and the kernel may grow/shrink its resident set
  under memory pressure.

### 3. Halogen self-report — ⚠️ demoted to supplementary detail

`GET /metrics` and `GET /health` carry **no memory-allocation metrics** —
no weight bytes, no process RSS. The only memory-adjacent series:

- `halogen:cache_bytes` — prompt-cache bytes (3.26 GB live).
- `llamacpp:kv_cache_tokens` / `kv_cache_usage_ratio` /
  `halogen:kv_pool_positions` — KV pool in **positions, not bytes**
  (434,688 → 446,720 during load; ratio 0.829 → 0.852 of the 524,288 pool).

Use these for the KV/prompt-cache sub-panel, not for "model allocated".

### 4. `rocm-smi` — ❌ rejected

`rocm-smi --showmeminfo vram` reports **512 MiB total / 215 MiB used** —
the iGPU's dedicated carve-out, not the unified allocation. Useless here.

### 5. cgroup / `podman stats` — ❌ rejected (silent undercount)

| Source | Reported | Actual (RSS) |
|---|---|---|
| container cgroup `memory.current` | 11.0 GB | 86.3 GB |
| `podman stats` MEM USAGE | 4.1 GB | 86.3 GB |

Cause: cgroup v2 charges page cache to the cgroup that **first touched**
the pages. The model files were faulted in by earlier processes (download/
copy, prior container runs), so the mmap weight pages are charged outside
the container's cgroup and never migrate. Any cgroup-based memory metric
will be wrong by ~8× on this host.

## Idle vs loaded delta

Load barely moves memory: RSS +88 MB, `MemAvailable` −16 MB for a
1,200-token generation. The KV pool is **pre-allocated at startup**, so
traffic changes KV *utilisation*, not allocation. The memory gauge will be
nearly static by design; the interesting time-series is KV usage ratio and
prompt-cache bytes.

## Decisions for Phase 2

1. **Unified total** (`/proc/meminfo` collector): report `MemTotal`,
   `used = MemTotal − MemAvailable`. Never use `MemFree` as "free".
2. **Model allocation** (engine collector): sum `VmRSS` of host-visible
   engine processes (`pgrep -x flash_serve`, re-resolve PID each poll —
   it changes on container restart). Optionally split via `smaps_rollup`
   into `file-backed` (weights) vs `anonymous` (KV + prompt cache).
3. **Halogen adapter** keeps reporting `cache_bytes` + KV positions/ratio
   as supplementary series; do **not** wait for a Halogen memory self-report.
4. **Drop `rocm-smi` and cgroup/podman memory stats** from the fallback
   chain entirely (decision 3.2's "spike-validated fallbacks" resolve to:
   meminfo + engine RSS, both validated).
5. Collector overhead: all sources are local procfs/HTTP reads; sampling
   every 5 s (decision 4.2) is trivially cheap.
