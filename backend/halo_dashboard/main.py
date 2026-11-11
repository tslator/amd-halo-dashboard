"""FastAPI app implementing docs/openapi.yaml (bead ahd-hvp).

Binds 127.0.0.1:8777 (nginx on :8081 is the LAN front door; decisions
6.1–6.3: LAN-only, plain HTTP, no auth). The sampler task is managed by
the app lifespan: it starts on startup, collects immediately, then polls
every HALO_SAMPLE_INTERVAL_S seconds.

Error contract (decision 5.4): collector failures are expressed *inside*
the response body (ok=false / stale=true / error, last good data) and
HTTP status stays 200. Only a backend-internal fault yields 500.

CORS is permissive (allow_origins=["*"]) so the static frontend can be
served from a different port during local demo; acceptable because the
deployment is LAN-only and unauthenticated anyway (6.1–6.3).
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Any, Literal

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from .collectors.base import Collector, utc_now_iso
from .collectors.inference import InferenceCollector
from .collectors.memory import MemoryCollector
from .config import Settings
from .sampler import Sampler
from .store import HistoryStore

Window = Literal["1h", "6h", "24h", "7d"]
SOURCE_NAMES = ("memory", "inference")


def _not_collected_yet(source: str) -> dict[str, Any]:
    return {
        "source": source,
        "ok": False,
        "stale": True,
        "error": "no collection has completed yet",
        "timestamp": utc_now_iso(),
        "data": None,
    }


def _envelope(state: dict[str, Any]) -> dict[str, Any]:
    """SourceStatus fields only (for history results)."""
    return {
        "source": state["source"],
        "ok": state["ok"],
        "stale": state["stale"],
        "error": state.get("error"),
        "timestamp": state["timestamp"],
    }


def create_app(
    settings: Settings | None = None,
    store: HistoryStore | None = None,
    collectors: list[Collector] | None = None,
) -> FastAPI:
    """App factory. Tests inject a temp store and fake collectors."""
    settings = settings or Settings.from_env()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.settings = settings
        app.state.store = store or HistoryStore(settings.db_path)
        owned = collectors is None
        app.state.collectors = list(collectors) if collectors is not None else [
            MemoryCollector(),
            InferenceCollector(settings.halogen_base_url),
        ]
        sampler = Sampler(app.state.collectors, app.state.store,
                          interval_s=settings.sample_interval_s,
                          retention_days=settings.retention_days)
        app.state.sampler = sampler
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
        return sampler.latest.get(source) or _not_collected_yet(source)

    @app.get("/api/v1/health")
    def get_health() -> dict[str, Any]:
        sources = [
            {k: latest(name)[k] for k in ("source", "ok", "stale", "error")}
            for name in SOURCE_NAMES
        ]
        status = "ok" if all(s["ok"] for s in sources) else "degraded"
        return {"status": status, "time": utc_now_iso(), "sources": sources}

    @app.get("/api/v1/memory")
    def get_memory() -> dict[str, Any]:
        return latest("memory")

    @app.get("/api/v1/inference")
    def get_inference() -> dict[str, Any]:
        return latest("inference")

    @app.get("/api/v1/memory/history")
    def get_memory_history(window: Window = "1h") -> dict[str, Any]:
        points = app.state.store.memory_history(window)
        return {**_envelope(latest("memory")), "window": window, "points": points}

    @app.get("/api/v1/inference/history")
    def get_inference_history(window: Window = "1h") -> dict[str, Any]:
        points = app.state.store.inference_history(window)
        return {**_envelope(latest("inference")), "window": window, "points": points}

    return app


app = create_app()


if __name__ == "__main__":
    import uvicorn

    s = Settings.from_env()
    uvicorn.run("halo_dashboard.main:app", host=s.bind_host, port=s.bind_port)
