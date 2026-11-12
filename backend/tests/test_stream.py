"""SSE stream tests (beads ahd-zml.2, ahd-zml.5).

Covers the three layers the feature spans: the :class:`Broadcaster` fan-out
(drop-oldest, idempotent unsubscribe), the sampler's publish hook (tick
payload, error hardening), and the ``GET /api/v1/stream`` endpoint (initial
snapshot event before any tick, heartbeats within the timeout, subscriber
cap, no queue leak on disconnect). The wire contract is checked twice over:
each event body validates against :class:`models.StreamSnapshot` *and*
against the ``text/event-stream`` schema declared in docs/openapi.yaml.
"""

import asyncio
import json
import time

from fastapi.testclient import TestClient
from halo_dashboard.config import Settings
from halo_dashboard.main import _format_snapshot, create_app
from halo_dashboard.models import StreamSnapshot
from halo_dashboard.sampler import Sampler
from halo_dashboard.store import HistoryStore
from halo_dashboard.stream import Broadcaster
from tests.test_api_contract import (
    CPU_DATA,
    DISK_DATA,
    INF_DATA,
    MEM_DATA,
    POWER_DATA,
    TEMP_DATA,
    FakeCollector,
)
from tests.test_openapi_contract import VALIDATOR, stream_event_schema

#: Resolved ``text/event-stream`` schema as declared on the path itself,
#: so the test validates against what the spec actually serves.
STREAM_EVENT_SCHEMA = stream_event_schema()


def _collectors() -> list[FakeCollector]:
    return [
        FakeCollector("memory", "ok", MEM_DATA),
        FakeCollector("inference", "ok", INF_DATA),
        FakeCollector("cpu", "ok", CPU_DATA),
        FakeCollector("temperature", "ok", TEMP_DATA),
        FakeCollector("power", "ok", POWER_DATA),
        FakeCollector("disk", "ok", DISK_DATA),
    ]


def make_stream_client(tmp_path, max_streams: int = 8, heartbeat_s: float = 0.05):
    """Client with a fast heartbeat so tests do not wait 5 s for a ping."""
    app = create_app(
        settings=Settings(
            db_path=str(tmp_path / "stream.db"), sample_interval_s=3600,
            stream_heartbeat_s=heartbeat_s, max_streams=max_streams,
        ),
        store=HistoryStore(tmp_path / "stream.db"),
        collectors=_collectors(),
    )
    return TestClient(app)


# -- Broadcaster ---------------------------------------------------------------


def test_subscribe_unsubscribe_is_idempotent():
    b = Broadcaster()
    q = b.subscribe()
    assert b.count == 1
    b.unsubscribe(q)
    b.unsubscribe(q)  # second call from a finally block must not raise
    assert b.count == 0


def test_publish_drop_oldest_on_overflow():
    """A stalled client must never slow a sampler tick (ahd-zml)."""

    async def scenario():
        b = Broadcaster()
        q = b.subscribe()
        for i in range(5):  # maxsize is 2
            b.publish({"n": i})
        assert q.qsize() == 2
        assert (await q.get())["n"] == 3  # oldest dropped, newest kept
        assert (await q.get())["n"] == 4

    asyncio.run(scenario())


def test_publish_reaches_every_subscriber():
    b = Broadcaster()
    a, c = b.subscribe(), b.subscribe()
    b.publish({"n": 1})
    assert a.qsize() == c.qsize() == 1


# -- sampler publish hook --------------------------------------------------------


def test_sampler_publishes_one_snapshot_per_tick(tmp_path):
    async def scenario():
        store = HistoryStore(tmp_path / "pub.db")
        broadcaster = Broadcaster()
        sampler = Sampler(_collectors(), store, broadcaster=broadcaster)
        queue = broadcaster.subscribe()
        await sampler.collect_once()
        payload = queue.get_nowait()
        assert payload["tick"] == 1
        assert payload["time"].endswith("Z")
        assert [env["source"] for env in payload["sources"]] == [
            "memory", "inference", "cpu", "temperature", "power", "disk",
        ]
        assert payload["sources"][0]["data"] == MEM_DATA

    asyncio.run(scenario())


def test_sampler_survives_a_publish_error(tmp_path):
    """Same hardening rule as ahd-2zr.1: a stream fault never kills the loop."""

    class ExplodingBroadcaster:
        count = 0

        def publish(self, payload):
            raise RuntimeError("boom")

    async def scenario():
        store = HistoryStore(tmp_path / "boom.db")
        sampler = Sampler(_collectors(), store, broadcaster=ExplodingBroadcaster())
        await sampler.collect_once()
        assert sampler.errors == 1
        assert sampler.ticks == 1
        assert sampler.latest["memory"]["ok"] is True  # REST path unaffected

    asyncio.run(scenario())


def test_sampler_without_broadcaster_stays_standalone(tmp_path):
    """The module boundary holds: a sampler with no server still ticks."""

    async def scenario():
        sampler = Sampler(_collectors(), HistoryStore(tmp_path / "solo.db"))
        await sampler.collect_once()
        assert sampler.ticks == 1

    asyncio.run(scenario())


# -- event formatting -------------------------------------------------------------


def test_format_snapshot_validates_through_pydantic():
    event = _format_snapshot({"tick": 7, "time": "2026-11-12T12:00:00Z", "sources": []})
    assert event.startswith("id: 7\nevent: snapshot\ndata: {")
    assert event.endswith("\n\n")


def test_format_snapshot_drops_invalid_payload():
    """A validation failure is a logged error, never a malformed event."""
    assert _format_snapshot({"tick": "not-a-number", "time": "x", "sources": []}) is None
    assert _format_snapshot({}) is None


# -- GET /api/v1/stream -------------------------------------------------------------


def test_stream_initial_snapshot_arrives_before_any_tick(tmp_path):
    """The connect-time snapshot is emitted immediately (ahd-zml.2 design):
    it arrives with only the startup tick done — no sampler tick is waited
    for — and the payload satisfies both declared contracts."""
    with make_stream_client(tmp_path) as client:
        t0 = time.monotonic()
        with client.stream("GET", "/api/v1/stream") as resp:
            assert resp.status_code == 200
            assert resp.headers["content-type"].startswith("text/event-stream")
            assert resp.headers["cache-control"] == "no-store"
            assert resp.headers["x-accel-buffering"] == "no"
            seen: list[str] = []
            data = None
            for line in resp.iter_lines():
                if line:
                    seen.append(line)
                if line.startswith("data: "):
                    data = json.loads(line[len("data: "):])
                    break
        assert data is not None, f"no data event in {seen}"
        assert time.monotonic() - t0 < 2.0, "initial event must not wait for a tick"
        # the event is a well-formed SSE snapshot event...
        assert "event: snapshot" in seen
        assert any(s.startswith("id: ") for s in seen)
        # ...emitted from the startup snapshot: sample_interval_s=3600 means
        # no second tick could have run, and the id is the startup tick.
        assert client.app.state.sampler.ticks == data["tick"] == 1
        # ...whose payload validates against the pydantic model...
        StreamSnapshot.model_validate(data)
        # ...and against the text/event-stream schema in docs/openapi.yaml,
        # all six source envelopes included.
        VALIDATOR(STREAM_EVENT_SCHEMA).validate(data)
        # sources is an ordered array in SOURCE_NAMES order (contract).
        assert [s["source"] for s in data["sources"]] == [
            "memory", "inference", "cpu", "temperature", "power", "disk",
        ]
        assert data["sources"][0]["data"] == MEM_DATA
        # the per-source envelope is exactly what the REST route serves.
        assert data["sources"][0] == client.get("/api/v1/memory").json()


def test_stream_emits_heartbeat_pings_between_ticks(tmp_path):
    """With sample_interval_s=3600 no tick can occur during the test, so a
    ping arriving proves the heartbeat is timer-driven, not tick-driven."""
    with (
        make_stream_client(tmp_path, heartbeat_s=0.05) as client,
        client.stream("GET", "/api/v1/stream") as resp,
    ):
        t0 = time.monotonic()
        ping = None
        for line in resp.iter_lines():
            if line.startswith(": ping"):
                ping = line
                break
        assert ping is not None
        assert ping[len(": ping "):].endswith("Z")
        assert time.monotonic() - t0 < 2.0  # heartbeat_s is 0.05


def test_stream_cap_returns_503_with_retry_after(tmp_path):
    with make_stream_client(tmp_path, max_streams=1) as client:
        queue = client.app.state.broadcaster.subscribe()  # occupy the only slot
        try:
            resp = client.get("/api/v1/stream")
            assert resp.status_code == 503
            assert int(resp.headers["retry-after"]) >= 1
        finally:
            client.app.state.broadcaster.unsubscribe(queue)


def test_health_reports_subscribers(tmp_path):
    with make_stream_client(tmp_path) as client:
        broadcaster = client.app.state.broadcaster
        assert client.get("/api/v1/health").json()["sampler"]["subscribers"] == 0
        queue = broadcaster.subscribe()
        try:
            assert client.get("/api/v1/health").json()["sampler"]["subscribers"] == 1
        finally:
            broadcaster.unsubscribe(queue)


def test_disconnect_unsubscribes_no_queue_leak(tmp_path):
    with make_stream_client(tmp_path) as client:
        broadcaster = client.app.state.broadcaster
        with client.stream("GET", "/api/v1/stream") as resp:
            for line in resp.iter_lines():
                if line.startswith("data: "):
                    break
        deadline = time.monotonic() + 2.0
        while broadcaster.count and time.monotonic() < deadline:
            time.sleep(0.02)
        assert broadcaster.count == 0
