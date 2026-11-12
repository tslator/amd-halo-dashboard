"""Halogen inference adapter (bead ahd-gcw, docs/spike-2-halogen-metrics.md).

One poll per ``collect()``: ``GET {base}/health`` (model, queue counters,
slots, versions) + ``GET {base}/metrics`` (Prometheus text). Field names
match ``InferenceData`` in docs/openapi.yaml exactly.

Notes from spike 2:

- The throughput gauges (``llamacpp:*_tokens_seconds``) are averages
  *since the previous scrape*, so the sampler's inference interval
  (default 5 s, configurable via ``HALO_SAMPLE_INTERVAL_INFERENCE_S``)
  defines their window (documented in the OpenAPI spec).
- ``/health`` runs a ~1 s engine capability probe, so it is polled at the
  sampler cadence only, never sub-second (enforced in config.py).
- ``kv_cache_total_tokens`` is the KV pool capacity; the live series for
  that is ``halogen:kv_pool_positions`` (``llamacpp:kv_cache_tokens`` is
  the *used* positions — ratio = used / pool, verified against the
  evidence payloads: 487680 / 524288 = 0.9301757812).
"""

from __future__ import annotations

import asyncio
import re
from typing import Any

import httpx

from .base import LastGoodMixin, utc_now_iso

DEFAULT_TIMEOUT_S = 3.0

_BUILD_INFO_RE = re.compile(r'^halogen:build_info\{([^}]*)\}', re.MULTILINE)
_LABEL_RE = re.compile(r'(\w+)="([^"]*)"')


def parse_prometheus(text: str) -> dict[str, float]:
    """Minimal Prometheus text-exposition parser.

    Handles ``name value`` and ``name{labels} value`` sample lines and
    ignores comments/blank lines. Metric names keep their colons
    (``llamacpp:prompt_tokens_total``). Labels are dropped except on
    ``halogen:build_info`` (parsed separately for version/model fallback).
    """
    samples: dict[str, float] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split()
        if len(parts) < 2:
            continue
        name, raw = parts[0], parts[1]
        try:
            samples[name.split("{", 1)[0]] = float(raw)
        except ValueError:
            continue
    return samples


def parse_build_info(text: str) -> dict[str, str]:
    """Extract {version, engine_version, model} labels from build_info."""
    m = _BUILD_INFO_RE.search(text)
    return dict(_LABEL_RE.findall(m.group(1))) if m else {}


def _as_int(value: float | None) -> int | None:
    return None if value is None else int(value)


def derive_status(health: dict[str, Any]) -> str:
    """Busy/idle from the queue counters, with ``busy`` only as a fallback.

    The ``/health`` ``busy`` flag is unreliable on halogen 0.20.1: measured
    over two real requests of 53.2 s and 45.1 s (``max_tokens=4000``), it
    stayed ``false`` in 136 of 136 samples while ``in_flight`` was 1 in 82
    of them and ``llamacpp:requests_processing`` agreed (ahd-13y). The
    counters are the signal; ``busy`` is kept for runtimes that expose only
    that field.
    """
    if health.get("in_flight") or health.get("queued") or health.get("busy"):
        return "busy"
    return "idle"


def map_inference_data(health: dict[str, Any], samples: dict[str, float],
                       build_info: dict[str, str]) -> dict[str, Any]:
    """Map observed payloads onto the OpenAPI InferenceData shape."""
    version = health.get("version") or {}
    ratio = samples.get("llamacpp:kv_cache_usage_ratio")
    kv_used = _as_int(samples.get("llamacpp:kv_cache_tokens"))
    kv_total = _as_int(samples.get("halogen:kv_pool_positions"))
    if ratio is None and kv_used is not None and kv_total:
        ratio = kv_used / kv_total
    return {
        "status": derive_status(health),
        "model": health.get("model") or build_info.get("model"),
        "version_api": version.get("api") or build_info.get("version"),
        "version_engine": version.get("engine") or build_info.get("engine_version"),
        "slots": health.get("slots"),
        "in_flight": health.get("in_flight"),
        "queued": health.get("queued"),
        "prompt_tokens_per_s": samples.get("llamacpp:prompt_tokens_seconds"),
        "generated_tokens_per_s": samples.get("llamacpp:predicted_tokens_seconds"),
        "prompt_tokens_total": _as_int(samples.get("llamacpp:prompt_tokens_total")),
        "tokens_predicted_total": _as_int(samples.get("llamacpp:tokens_predicted_total")),
        "requests_total": _as_int(samples.get("halogen:requests_total")),
        "kv_cache_tokens": kv_used,
        "kv_cache_total_tokens": kv_total,
        "kv_cache_usage_ratio": ratio,
        "prompt_cache_bytes": _as_int(samples.get("halogen:cache_bytes")),
    }


class InferenceCollector(LastGoodMixin):
    name = "inference"

    def __init__(
        self,
        base_url: str = "http://amd-halo.local:8080",
        timeout_s: float = DEFAULT_TIMEOUT_S,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        super().__init__()
        self.base_url = base_url.rstrip("/")
        self.timeout_s = timeout_s
        self._client = client
        self._owns_client = client is None

    async def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=self.timeout_s)
        return self._client

    async def aclose(self) -> None:
        if self._owns_client and self._client is not None:
            await self._client.aclose()
            self._client = None

    async def collect(self) -> dict[str, Any]:
        try:
            client = await self._get_client()
            # return_exceptions=True so a failing /health cannot leave the
            # sibling /metrics task orphaned with an unretrieved exception;
            # the first error is re-raised to keep the message below intact
            # (ahd-2zr.13).
            health_resp, metrics_resp = await asyncio.gather(
                client.get(f"{self.base_url}/health"),
                client.get(f"{self.base_url}/metrics"),
                return_exceptions=True,
            )
            for resp in (health_resp, metrics_resp):
                if isinstance(resp, BaseException):
                    raise resp
            health_resp.raise_for_status()
            metrics_resp.raise_for_status()
            data = map_inference_data(
                health_resp.json(),
                parse_prometheus(metrics_resp.text),
                parse_build_info(metrics_resp.text),
            )
        except Exception as exc:
            return self._failure(f"halogen unreachable or malformed: {exc}")
        return self._success(data, utc_now_iso())
