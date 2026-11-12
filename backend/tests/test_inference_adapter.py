"""Unit tests for the Halogen inference adapter (bead ahd-l35, ahd-gcw).

Fixtures are the real payloads captured in docs/evidence/ (spike 2).
"""

import asyncio
import json

import httpx
import pytest
from halo_dashboard.collectors.inference import (
    InferenceCollector,
    parse_build_info,
    parse_prometheus,
)

from conftest import FIXTURES

HEALTH = json.loads((FIXTURES / "halogen-health.json").read_text())
METRICS_TEXT = (FIXTURES / "halogen-metrics.txt").read_text()


def run(coro):
    return asyncio.run(coro)


def make_client(healthy: bool = True) -> httpx.AsyncClient:
    def handler(request: httpx.Request) -> httpx.Response:
        if not healthy:
            raise httpx.ConnectError("all connection attempts failed", request=request)
        if request.url.path == "/health":
            return httpx.Response(200, json=HEALTH)
        if request.url.path == "/metrics":
            return httpx.Response(200, text=METRICS_TEXT)
        return httpx.Response(404)

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def test_prometheus_parser():
    samples = parse_prometheus(METRICS_TEXT)
    assert samples["llamacpp:prompt_tokens_total"] == 261227
    assert samples["llamacpp:prompt_tokens_seconds"] == pytest.approx(1832.715477)
    assert samples["halogen:cache_bytes"] == 3258910256
    assert samples["halogen:build_info"] == 1


def test_build_info_labels():
    info = parse_build_info(METRICS_TEXT)
    assert info == {"version": "0.20.1", "engine_version": "0.20.1",
                    "model": "halogen-qwen3.8-flash-next"}


def test_field_mapping_matches_openapi():
    collector = InferenceCollector(client=make_client())
    result = run(collector.collect())

    assert result["source"] == "inference"
    assert result["ok"] is True and result["stale"] is False
    data = result["data"]
    assert set(data) == {
        "status", "model", "version_api", "version_engine", "slots", "in_flight",
        "queued", "prompt_tokens_per_s", "generated_tokens_per_s",
        "prompt_tokens_total", "tokens_predicted_total", "requests_total",
        "kv_cache_tokens", "kv_cache_total_tokens", "kv_cache_usage_ratio",
        "prompt_cache_bytes",
    }
    # /health-derived
    assert data["status"] == "idle"  # health "busy": false
    assert data["model"] == "halogen-qwen3.8-flash-next"
    assert data["version_api"] == "0.20.1"
    assert data["version_engine"] == "0.20.1"
    assert data["slots"] == 4
    assert data["in_flight"] == 0
    assert data["queued"] == 0
    # /metrics-derived (values from docs/evidence/halogen-metrics.txt)
    assert data["prompt_tokens_per_s"] == pytest.approx(1832.715477)
    assert data["generated_tokens_per_s"] == pytest.approx(78.34217842)
    assert data["prompt_tokens_total"] == 261227
    assert data["tokens_predicted_total"] == 141858
    assert data["requests_total"] == 197
    assert data["kv_cache_tokens"] == 487680
    assert data["kv_cache_total_tokens"] == 524288  # halogen:kv_pool_positions
    assert data["kv_cache_usage_ratio"] == pytest.approx(0.9301757812)
    assert data["prompt_cache_bytes"] == 3258910256


def test_busy_flag_maps_to_status():
    busy_health = dict(HEALTH, busy=True, in_flight=2)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/health":
            return httpx.Response(200, json=busy_health)
        return httpx.Response(200, text=METRICS_TEXT)

    collector = InferenceCollector(client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    data = run(collector.collect())["data"]
    assert data["status"] == "busy"
    assert data["in_flight"] == 2


def status_for(**health_overrides) -> str:
    """Status the adapter reports for a /health payload with these overrides."""
    health = dict(HEALTH, **health_overrides)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/health":
            return httpx.Response(200, json=health)
        return httpx.Response(200, text=METRICS_TEXT)

    collector = InferenceCollector(client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    return run(collector.collect())["data"]["status"]


def test_in_flight_drives_status_when_busy_flag_is_stuck():
    """ahd-13y: halogen 0.20.1 keeps /health `busy` false during real work.

    Measured over two requests of 53.2 s and 45.1 s: busy=false in 136/136
    samples while in_flight was 1 in 82 of them.
    """
    assert status_for(busy=False, in_flight=1, queued=0) == "busy"


def test_queued_requests_count_as_busy():
    assert status_for(busy=False, in_flight=0, queued=3) == "busy"


def test_no_work_is_idle():
    assert status_for(busy=False, in_flight=0, queued=0) == "idle"


def test_missing_counters_fall_back_to_busy_flag():
    """Counters absent (older runtime): the `busy` flag still decides."""
    assert status_for(busy=True, in_flight=None, queued=None) == "busy"
    assert status_for(busy=False, in_flight=None, queued=None) == "idle"


def test_unreachable_serves_last_good_then_null():
    # Never succeeded: data null.
    collector = InferenceCollector(client=make_client(healthy=False))
    bad = run(collector.collect())
    assert bad["ok"] is False and bad["stale"] is True
    assert bad["data"] is None
    assert "unreachable" in bad["error"]

    # Succeed once, then go down: last good value with stale:true.
    collector_ok = InferenceCollector(client=make_client())
    good = run(collector_ok.collect())
    assert good["ok"] is True
    collector_ok._client = make_client(healthy=False)
    stale = run(collector_ok.collect())
    assert stale["ok"] is False and stale["stale"] is True
    assert stale["data"] == good["data"]
    assert stale["timestamp"] == good["timestamp"]


def test_http_error_status_is_a_failure():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(502, text="bad gateway")

    collector = InferenceCollector(client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    result = run(collector.collect())
    assert result["ok"] is False and result["stale"] is True
    assert result["data"] is None
