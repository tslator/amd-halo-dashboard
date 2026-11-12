"""FastAPI app implementing docs/openapi.yaml (bead ahd-hvp).

Binds 127.0.0.1:8777 (nginx on :8082 is the LAN front door; decisions
6.1–6.3: LAN-only, plain HTTP, no auth). The sampler task is managed by
the app lifespan: it starts on startup, collects immediately, then samples
each source on its own cadence (``HALO_SAMPLE_INTERVAL_S`` default,
``HALO_SAMPLE_INTERVAL_<SOURCE>_S`` overrides; ahd-27i).

Error contract (decision 5.4): collector failures are expressed *inside*
the response body (ok=false / stale=true / error, last good data) and
HTTP status stays 200. Only a backend-internal fault yields 500.

Every route declares a ``response_model`` from :mod:`.models`, so the
declared contract is enforced at request time instead of only in
documentation (ahd-2zr.3).

CORS is permissive (allow_origins=["*"]) so the static frontend can be
served from a different port during local demo; acceptable because the
deployment is LAN-only and unauthenticated anyway (6.1–6.3).
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse

from .collectors.base import Collector, utc_now_iso
from .collectors.cpu import CpuCollector
from .collectors.disk import DiskCollector
from .collectors.inference import InferenceCollector
from .collectors.memory import MemoryCollector
from .collectors.power import PowerCollector
from .collectors.temperature import TempCollector
from .config import Settings
from .log import configure_logging, get_logger
from .models import (
    CpuHistoryResult,
    CpuResult,
    DiskHistoryResult,
    DiskResult,
    HealthResponse,
    InferenceHistoryResult,
    InferenceResult,
    MemoryHistoryResult,
    MemoryResult,
    PowerHistoryResult,
    PowerResult,
    SamplerHealth,
    SourceHealth,
    StreamSnapshot,
    TempHistoryResult,
    TempResult,
)
from .sampler import Sampler, not_collected_envelope
from .specs import Window, freshness_for_interval
from .store import HistoryStore
from .stream import Broadcaster
from .tables import SOURCE_NAMES

log = get_logger("api")


def _format_snapshot(payload: dict[str, Any]) -> str | None:
    """Serialise one snapshot as an SSE ``snapshot`` event.

    A stream cannot declare a ``response_model``, so events go through
    :class:`StreamSnapshot` instead: a payload that fails validation is a
    logged backend bug, dropped rather than emitted malformed (ahd-2zr.3's
    rule, carried over to the stream).
    """
    try:
        snapshot = StreamSnapshot.model_validate(payload)
    except Exception:  # noqa: BLE001 - a malformed event is worse than a skipped tick
        log.exception("stream: dropping invalid snapshot payload")
        return None
    return f"id: {snapshot.tick}\nevent: snapshot\ndata: {snapshot.model_dump_json()}\n\n"


def _envelope(state: dict[str, Any]) -> dict[str, Any]:
    """SourceStatus fields only (for history results)."""
    return {
        "source": state.get("source"),
        "ok": bool(state.get("ok")),
        "stale": bool(state.get("stale")),
        "error": state.get("error"),
        "timestamp": state.get("timestamp") or utc_now_iso(),
    }


def create_app(
    settings: Settings | None = None,
    store: HistoryStore | None = None,
    collectors: list[Collector] | None = None,
) -> FastAPI:
    """App factory. Tests inject a temp store and fake collectors."""
    settings = settings or Settings.from_env()
    configure_logging(settings.log_level)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.settings = settings
        app.state.store = store or HistoryStore(
            settings.resolved_db_path,
            sample_interval_s=settings.sample_interval_s,
            source_intervals=settings.source_interval_overrides,
        )
        owned = collectors is None
        app.state.collectors = list(collectors) if collectors is not None else [
            MemoryCollector(),
            InferenceCollector(settings.halogen_base_url),
            CpuCollector(),
            TempCollector(),
            PowerCollector(),
            DiskCollector(),
        ]
        # Per-source cadence (ahd-27i): the settings own the schedule, so an
        # injected or custom collector is armed from the same knobs.
        for c in app.state.collectors:
            c.interval_s = settings.interval_for(c.name)
        app.state.broadcaster = Broadcaster()
        sampler = Sampler(app.state.collectors, app.state.store,
                          interval_s=settings.sample_interval_s,
                          retention_days=settings.retention_days,
                          broadcaster=app.state.broadcaster)
        app.state.sampler = sampler
        log.info(
            "starting: %s db=%s",
            ", ".join(f"{c.name}={c.interval_s:g}s" for c in app.state.collectors),
            app.state.store.path,
        )
        await sampler.collect_once()  # first data available before serving
        sampler.start()
        try:
            yield
        finally:
            await sampler.stop()
            if owned:
                for c in app.state.collectors:
                    close = getattr(c, "aclose", None)
                    if close is not None:
                        await close()
            log.info("stopped after %d ticks (%d tick errors)", sampler.ticks, sampler.errors)

    app = FastAPI(
        title="AMD Halo Dashboard API",
        version="1.0.0",
        docs_url=None,
        redoc_url=None,
        lifespan=lifespan,
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_methods=["GET"],
        allow_headers=["*"],
    )

    def latest(source: str) -> dict[str, Any]:
        sampler: Sampler = app.state.sampler
        return sampler.latest.get(source) or not_collected_envelope(source)

    @app.get("/api/v1/health", response_model=HealthResponse)
    def get_health() -> HealthResponse:
        """Liveness of the *sampler*, not just of the last cached envelope.

        ``ok`` requires every source to be ok, the sampler task to have
        completed a sub-tick within ``3 ×`` the *slowest* source interval,
        and at least one source to exist — a dead task or a mis-wired app
        with no collectors reports ``degraded`` instead of ``ok``
        (ahd-2zr.1, .16). Freshness is per-source (ahd-27i): a 2 s memory
        source goes stale three ticks in, not three inference ticks in.
        """
        sampler: Sampler = app.state.sampler
        freshness = {
            name: freshness_for_interval(settings.interval_for(name))
            for name in SOURCE_NAMES
        }
        sources = [
            SourceHealth(
                source=name,
                ok=bool(latest(name).get("ok")),
                stale=bool(latest(name).get("stale")),
                error=latest(name).get("error"),
                age_s=freshness[name].age_seconds(latest(name)),
                consecutive_failures=sampler.consecutive_failures.get(name, 0),
            )
            for name in SOURCE_NAMES
        ]
        tick_age_s = sampler.age_seconds()
        sampler_max_age = max(f.max_age_s for f in freshness.values())
        sampler_fresh = tick_age_s is not None and tick_age_s <= sampler_max_age
        healthy = bool(sources) and all(s.ok for s in sources) and sampler_fresh
        return HealthResponse(
            status="ok" if healthy else "degraded",
            time=utc_now_iso(),
            sampler=SamplerHealth(
                last_tick_age_s=tick_age_s, ticks=sampler.ticks, errors=sampler.errors,
                subscribers=app.state.broadcaster.count,
            ),
            sources=sources,
        )

    @app.get("/api/v1/memory", response_model=MemoryResult)
    def get_memory() -> dict[str, Any]:
        return latest("memory")

    @app.get("/api/v1/inference", response_model=InferenceResult)
    def get_inference() -> dict[str, Any]:
        return latest("inference")

    @app.get("/api/v1/cpu", response_model=CpuResult)
    def get_cpu() -> dict[str, Any]:
        return latest("cpu")

    @app.get("/api/v1/temp", response_model=TempResult)
    def get_temp() -> dict[str, Any]:
        return latest("temperature")

    @app.get("/api/v1/power", response_model=PowerResult)
    def get_power() -> dict[str, Any]:
        return latest("power")

    @app.get("/api/v1/disk", response_model=DiskResult)
    def get_disk() -> dict[str, Any]:
        return latest("disk")

    @app.get("/api/v1/stream")
    async def get_stream() -> Response:
        """SSE snapshot stream (decision 5.1 as amended by ahd-zml).

        One ``snapshot`` event per sampler tick carrying every source
        envelope; heartbeat comment lines between ticks keep proxies from
        idling the connection. The REST snapshot routes stay permanently as
        the polling fallback.
        """
        broadcaster: Broadcaster = app.state.broadcaster
        sampler: Sampler = app.state.sampler
        # No await between the cap check and subscribe(): within the event
        # loop the two are atomic, so the cap cannot be raced by a burst of
        # reconnects.
        if broadcaster.count >= settings.max_streams:
            return Response(
                status_code=503,
                headers={"Retry-After": str(max(1, int(settings.sample_interval_s)))},
            )
        queue = broadcaster.subscribe()
        return StreamingResponse(
            _stream_events(sampler, broadcaster, queue),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
        )

    async def _stream_events(
        sampler: Sampler, broadcaster: Broadcaster, queue: asyncio.Queue
    ) -> AsyncIterator[str]:
        """Body of one SSE stream: initial snapshot, then ticks, then pings."""
        try:
            # Emit the current snapshot immediately: fixes first-paint and
            # makes the endpoint testable without waiting for a tick.
            event = _format_snapshot(sampler.snapshot_payload())
            if event is not None:
                yield event
            while True:
                try:
                    payload = await asyncio.wait_for(queue.get(), settings.stream_heartbeat_s)
                except TimeoutError:
                    yield f": ping {utc_now_iso()}\n\n"
                    continue
                event = _format_snapshot(payload)
                if event is not None:
                    yield event
        finally:
            # Runs on client disconnect (cancellation) as well as on clean
            # exit, so a dropped connection never leaks a queue.
            broadcaster.unsubscribe(queue)

    def history_result(source: str, window: str) -> dict[str, Any]:
        """Shared body of both history routes: envelope + window + points.

        The store and the registry do the per-source work, so a new source
        needs a route here and nothing else (ahd-2zr.6).
        """
        return {
            **_envelope(latest(source)),
            "window": window,
            "points": app.state.store.history(source, window),
        }

    @app.get("/api/v1/memory/history", response_model=MemoryHistoryResult)
    def get_memory_history(window: Window = "1h") -> dict[str, Any]:
        return history_result("memory", window)

    @app.get("/api/v1/inference/history", response_model=InferenceHistoryResult)
    def get_inference_history(window: Window = "1h") -> dict[str, Any]:
        return history_result("inference", window)

    @app.get("/api/v1/cpu/history", response_model=CpuHistoryResult)
    def get_cpu_history(window: Window = "1h") -> dict[str, Any]:
        return history_result("cpu", window)

    @app.get("/api/v1/temp/history", response_model=TempHistoryResult)
    def get_temp_history(window: Window = "1h") -> dict[str, Any]:
        return history_result("temperature", window)

    @app.get("/api/v1/power/history", response_model=PowerHistoryResult)
    def get_power_history(window: Window = "1h") -> dict[str, Any]:
        return history_result("power", window)

    @app.get("/api/v1/disk/history", response_model=DiskHistoryResult)
    def get_disk_history(window: Window = "1h") -> dict[str, Any]:
        return history_result("disk", window)

    return app


#: ASGI entrypoint for ``uvicorn halo_dashboard.main:app`` (the systemd
#: unit's fallback form). Constructing the app at import is intentional:
#: it keeps the string reference working; ``main()`` below is the form
#: that honours HALO_BIND_*.
app = create_app()


def main() -> None:
    """Console entrypoint: bind from settings so HALO_BIND_* takes effect.

    The unit used to run ``uvicorn halo_dashboard.main:app --host ... --port
    ...``, where the CLI flags silently overrode HALO_BIND_HOST/PORT and
    made them dead config (ahd-2zr.7).
    """
    import uvicorn

    settings = Settings.from_env()
    configure_logging(settings.log_level)
    uvicorn.run(create_app(settings), host=settings.bind_host, port=settings.bind_port)


if __name__ == "__main__":
    main()
