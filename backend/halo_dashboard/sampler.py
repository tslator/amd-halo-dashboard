"""Sampler loop (bead ahd-efk): polls every collector every 5 s (decision 4.2).

The sampler owns the *latest* source results that the API serves, writes
fresh successful samples to the SQLite store, and prunes old rows once a
minute. It runs as an asyncio task managed by the FastAPI lifespan.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from typing import Any

from .collectors.base import Collector, utc_now_iso
from .store import HistoryStore

_PRUNE_EVERY_N_TICKS = 12  # every 12 × 5 s = 60 s


class Sampler:
    def __init__(self, collectors: list[Collector], store: HistoryStore,
                 interval_s: float = 5.0, retention_days: int = 7) -> None:
        self.collectors = collectors
        self.store = store
        self.interval_s = interval_s
        self.retention_days = retention_days
        #: source name -> latest source result object (decision 5.4 envelope)
        self.latest: dict[str, dict[str, Any]] = {}
        self._task: asyncio.Task | None = None

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self.run(), name="halo-sampler")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    async def run(self) -> None:
        tick = 0
        while True:
            await asyncio.sleep(self.interval_s)
            await self.collect_once()
            tick += 1
            if tick % _PRUNE_EVERY_N_TICKS == 0:
                await asyncio.to_thread(self.store.prune, self.retention_days)

    async def collect_once(self) -> None:
        """One poll round: collect all sources, cache results, persist samples."""
        results = await asyncio.gather(
            *(c.collect() for c in self.collectors), return_exceptions=True
        )
        for collector, result in zip(self.collectors, results):
            if isinstance(result, BaseException):
                # Collectors swallow their own errors; this is a belt-and-
                # braces guard against a buggy/custom collector.
                result = {
                    "source": collector.name,
                    "ok": False,
                    "stale": True,
                    "error": f"collector crashed: {result!r}",
                    "timestamp": utc_now_iso(),
                    "data": None,
                }
            self.latest[collector.name] = result
            if result["ok"] and result["data"] is not None:
                await asyncio.to_thread(self._persist, collector.name, result["data"])

    def _persist(self, source: str, data: dict[str, Any]) -> None:
        t = int(datetime.now(timezone.utc).timestamp())
        if source == "memory":
            self.store.insert_memory(
                t, data.get("used_bytes"), data.get("total_bytes"),
                data.get("model_allocated_bytes"),
                gtt_used_bytes=data.get("gtt_used_bytes"),
                model_gpu_bytes=data.get("model_gpu_bytes"),
                dram_read_mb_per_s=data.get("dram_read_mb_per_s"),
                dram_write_mb_per_s=data.get("dram_write_mb_per_s"),
            )
        elif source == "inference":
            self.store.insert_inference(
                t, data.get("prompt_tokens_per_s"), data.get("generated_tokens_per_s"),
                data.get("kv_cache_usage_ratio"), data.get("in_flight"),
            )
