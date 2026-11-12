"""Live responses validated against docs/openapi.yaml (bead ahd-2zr.3).

The contract tests in ``test_api_contract.py`` encode hand-written
expectations, so the YAML and the code could drift in opposite directions
while the suite stayed green. This module closes that loop: every endpoint
response is validated against the schema the YAML actually declares, and a
payload with an undeclared field must fail. The SSE stream's declared
``text/event-stream`` schema is held to the same rule (ahd-zml.5).
"""

from pathlib import Path

import jsonschema
import pytest
import yaml
from fastapi.testclient import TestClient
from halo_dashboard.config import Settings
from halo_dashboard.main import create_app
from halo_dashboard.store import HistoryStore
from tests.test_api_contract import (
    CPU_DATA,
    INF_DATA,
    MEM_DATA,
    POWER_DATA,
    TEMP_DATA,
    FakeCollector,
    check_envelope,
    make_client,
    seed_store,
)

SPEC_PATH = Path(__file__).resolve().parents[2] / "docs" / "openapi.yaml"
SPEC = yaml.safe_load(SPEC_PATH.read_text())
VALIDATOR = jsonschema.Draft202012Validator  # OpenAPI 3.1 uses JSON Schema 2020-12


def resolve(node):
    """Inline every ``$ref`` so jsonschema can validate the result as-is."""
    if isinstance(node, dict):
        if "$ref" in node:
            target = SPEC
            for part in node["$ref"].lstrip("#/").split("/"):
                target = target[part]
            return resolve(target)
        return {k: resolve(v) for k, v in node.items()}
    if isinstance(node, list):
        return [resolve(v) for v in node]
    return node


def merge_all_of(schema: dict) -> dict:
    """Flatten a top-level ``allOf`` (SourceStatus + per-endpoint extras)."""
    if "allOf" not in schema:
        return schema
    merged: dict = {"type": "object", "properties": {}, "required": []}
    for part in schema["allOf"]:
        merged["properties"].update(part.get("properties", {}))
        merged["required"].extend(part.get("required", []))
    return merged


def response_schema(path: str) -> dict:
    """Merged schema for a GET endpoint's 200 JSON response."""
    media = SPEC["paths"][path]["get"]["responses"]["200"]["content"]["application/json"]
    return merge_all_of(resolve(media["schema"]))


def stream_event_schema() -> dict:
    """Resolved ``text/event-stream`` schema of GET /api/v1/stream (ahd-zml)."""
    media = (
        SPEC["paths"]["/api/v1/stream"]["get"]["responses"]["200"]["content"]
        ["text/event-stream"]
    )
    return resolve(media["schema"])


def check(path: str, payload: dict) -> None:
    VALIDATOR(response_schema(path)).validate(payload)


# -- endpoints ----------------------------------------------------------------


def test_spec_declares_every_endpoint():
    assert set(SPEC["paths"]) == {
        "/api/v1/health", "/api/v1/memory", "/api/v1/inference", "/api/v1/cpu",
        "/api/v1/temp", "/api/v1/power", "/api/v1/disk",
        "/api/v1/memory/history", "/api/v1/inference/history", "/api/v1/cpu/history",
        "/api/v1/temp/history", "/api/v1/power/history", "/api/v1/disk/history",
        "/api/v1/stream",
    }


def test_health_response_matches_spec(tmp_path):
    with make_client(tmp_path) as client:
        check("/api/v1/health", client.get("/api/v1/health").json())


def test_memory_snapshot_matches_spec(tmp_path):
    with make_client(tmp_path) as client:
        check("/api/v1/memory", client.get("/api/v1/memory").json())


def test_inference_snapshot_matches_spec(tmp_path):
    with make_client(tmp_path) as client:
        check("/api/v1/inference", client.get("/api/v1/inference").json())


def test_cpu_snapshot_matches_spec(tmp_path):
    with make_client(tmp_path) as client:
        check("/api/v1/cpu", client.get("/api/v1/cpu").json())


def test_temp_snapshot_matches_spec(tmp_path):
    with make_client(tmp_path) as client:
        check("/api/v1/temp", client.get("/api/v1/temp").json())


def test_power_snapshot_matches_spec(tmp_path):
    with make_client(tmp_path) as client:
        check("/api/v1/power", client.get("/api/v1/power").json())


def test_memory_history_matches_spec(tmp_path):
    store = seed_store(tmp_path)
    with make_client(tmp_path, store=store) as client:
        body = client.get("/api/v1/memory/history", params={"window": "6h"}).json()
        check("/api/v1/memory/history", body)
        assert body["points"], "seeded store should produce points"


def test_inference_history_matches_spec(tmp_path):
    store = seed_store(tmp_path)
    with make_client(tmp_path, store=store) as client:
        check("/api/v1/inference/history", client.get("/api/v1/inference/history").json())


def test_cpu_history_matches_spec(tmp_path):
    store = seed_store(tmp_path)
    with make_client(tmp_path, store=store) as client:
        body = client.get("/api/v1/cpu/history", params={"window": "6h"}).json()
        check("/api/v1/cpu/history", body)
        assert body["points"], "seeded store should produce points"


def test_temp_history_matches_spec(tmp_path):
    store = seed_store(tmp_path)
    with make_client(tmp_path, store=store) as client:
        body = client.get("/api/v1/temp/history", params={"window": "6h"}).json()
        check("/api/v1/temp/history", body)
        assert body["points"], "seeded store should produce points"


def test_power_history_matches_spec(tmp_path):
    store = seed_store(tmp_path)
    with make_client(tmp_path, store=store) as client:
        body = client.get("/api/v1/power/history", params={"window": "6h"}).json()
        check("/api/v1/power/history", body)
        assert body["points"], "seeded store should produce points"


def test_degraded_envelopes_still_match_spec(tmp_path):
    """The stale/never-succeeded states are contract states, not exceptions."""
    for mode in ("stale", "never"):
        with make_client(tmp_path, mem_mode=mode, inf_mode=mode, cpu_mode=mode,
                         temp_mode=mode, power_mode=mode) as client:
            for path, source in (
                ("/api/v1/memory", "memory"),
                ("/api/v1/inference", "inference"),
                ("/api/v1/cpu", "cpu"),
                ("/api/v1/temp", "temperature"),
                ("/api/v1/power", "power"),
            ):
                body = client.get(path).json()
                check(path, body)
                check_envelope(body, source)
            check("/api/v1/health", client.get("/api/v1/health").json())


# -- drift detection ----------------------------------------------------------


def test_spec_rejects_undeclared_memory_field():
    """The YAML is closed: a new collector key is a contract change, not data."""
    bad = dict(MEM_DATA, model_temperature_c=61.0)
    with pytest.raises(jsonschema.ValidationError):
        VALIDATOR(response_schema("/api/v1/memory")).validate(
            {"source": "memory", "ok": True, "stale": False,
             "timestamp": "2026-11-11T12:00:00Z", "data": bad}
        )


def test_spec_rejects_undeclared_inference_field():
    bad = dict(INF_DATA, surprise=1)
    with pytest.raises(jsonschema.ValidationError):
        VALIDATOR(response_schema("/api/v1/inference")).validate(
            {"source": "inference", "ok": True, "stale": False,
             "timestamp": "2026-11-11T12:00:00Z", "data": bad}
        )


def test_spec_rejects_undeclared_cpu_field():
    bad = dict(CPU_DATA, gpu_temperature_c=61.0)
    with pytest.raises(jsonschema.ValidationError):
        VALIDATOR(response_schema("/api/v1/cpu")).validate(
            {"source": "cpu", "ok": True, "stale": False,
             "timestamp": "2026-11-11T12:00:00Z", "data": bad}
        )


def test_spec_rejects_undeclared_temp_field():
    bad = dict(TEMP_DATA, package_temp_c=70.0)
    with pytest.raises(jsonschema.ValidationError):
        VALIDATOR(response_schema("/api/v1/temp")).validate(
            {"source": "temperature", "ok": True, "stale": False,
             "timestamp": "2026-11-11T12:00:00Z", "data": bad}
        )


def test_spec_rejects_undeclared_power_field():
    bad = dict(POWER_DATA, gpu_power_w=50.0)
    with pytest.raises(jsonschema.ValidationError):
        VALIDATOR(response_schema("/api/v1/power")).validate(
            {"source": "power", "ok": True, "stale": False,
             "timestamp": "2026-11-11T12:00:00Z", "data": bad}
        )


def test_endpoint_rejects_undeclared_field_at_runtime(tmp_path):
    """Same rule enforced by the response model: a stray key is a 500, not a
    silently dropped field (decision 5.4 reserves 500 for backend faults)."""
    store = HistoryStore(tmp_path / "extra.db")
    app = create_app(
        settings=Settings(db_path=str(tmp_path / "extra.db"), sample_interval_s=3600),
        store=store,
        collectors=[
            FakeCollector("memory", "ok", dict(MEM_DATA, model_temperature_c=61.0)),
            FakeCollector("inference", "ok", INF_DATA),
            FakeCollector("cpu", "ok", dict(CPU_DATA, gpu_temperature_c=61.0)),
        ],
    )
    with TestClient(app, raise_server_exceptions=False) as client:
        assert client.get("/api/v1/memory").status_code == 500
        assert client.get("/api/v1/inference").status_code == 200
        assert client.get("/api/v1/cpu").status_code == 500


def test_response_models_agree_with_spec():
    """The Pydantic models and the YAML must declare the same field sets."""
    from halo_dashboard.models import (
        CpuData,
        DiskData,
        InferenceData,
        MemoryData,
        PowerData,
        SamplerHealth,
        StreamSnapshot,
        TempData,
    )

    for model, path in ((MemoryData, "/api/v1/memory"), (InferenceData, "/api/v1/inference"),
                        (CpuData, "/api/v1/cpu"), (TempData, "/api/v1/temp"),
                        (PowerData, "/api/v1/power"), (DiskData, "/api/v1/disk")):
        data_schema = response_schema(path)["properties"]["data"]
        if "oneOf" in data_schema:  # data is `oneOf: [<Data>, null]`
            data_schema = next(s for s in data_schema["oneOf"] if s.get("type") == "object")
        assert set(data_schema["properties"]) == set(model.model_fields), path

    # Same drift rule for the pieces ahd-zml added: the SSE wrapper cannot
    # gain or lose a field on one side only, and neither can sampler health.
    assert set(stream_event_schema()["properties"]) == set(StreamSnapshot.model_fields)
    sampler_schema = response_schema("/api/v1/health")["properties"]["sampler"]
    assert set(sampler_schema["properties"]) == set(SamplerHealth.model_fields)


def test_stream_source_shapes_agree_with_rest():
    """The SSE per-source envelope cannot drift from the REST routes.

    ``StreamSnapshot.sources`` is an ordered array (memory, inference, cpu,
    temperature, power, disk per SOURCE_NAMES), so each ``oneOf`` member is
    compared against the matching REST schema *and* the REST response
    model: a renamed, added or dropped field on any side fails here
    (ahd-zml.5).
    """
    from halo_dashboard.models import (
        CpuResult,
        DiskResult,
        InferenceResult,
        MemoryResult,
        PowerResult,
        TempResult,
    )

    members = stream_event_schema()["properties"]["sources"]["items"]["oneOf"]
    rest_paths = ("/api/v1/memory", "/api/v1/inference", "/api/v1/cpu",
                  "/api/v1/temp", "/api/v1/power", "/api/v1/disk")
    for member, path, model in zip(
        members,
        rest_paths,
        (MemoryResult, InferenceResult, CpuResult, TempResult, PowerResult, DiskResult),
        strict=True,
    ):
        sse = merge_all_of(resolve(member))
        rest = response_schema(path)
        assert set(sse["properties"]) == set(rest["properties"]), path
        assert set(sse["required"]) == set(rest["required"]), path
        assert set(sse["properties"]) == set(model.model_fields), path
