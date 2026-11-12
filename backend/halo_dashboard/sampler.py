"""Sampler loop (bead ahd-efk): polls every collector every 5 s (decision 4.2).

The sampler owns the *latest* source results that the API serves, writes
fresh successful samples to the SQLite store, and prunes old rows once a
minute. It runs as an asyncio task managed by the FastAPI lifespan.

Two hardening rules, both from ahd-2zr.1:

* A tick must never kill the loop. Collector crashes were already absorbed,
  but a store error (disk full, locked DB, read-only state dir) propagated
  out of ``run``, ended the task and left the API serving the last cached
  envelope forever while ``/health`` still reported ``ok``.
* The loop must be observable. It keeps tick/error counters and a
  per-source consecutive-failure count, and logs state transitions rather
  than every tick (ahd-2zr.2).
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from typing import Any

from .collectors.base import Collector
from .log import get_logger
from .store import HistoryStore
from .stream import Broadcaster
from .tables import SOURCE_NAMES, SOURCES
from .timeutils import epoch_now, iso_to_epoch, utc_now_iso

_PRUNE_EVERY_N_TICKS = 12  # every 12 × 5 s = 60 s

log = get_logger("sampler")


def not_collected_envelope(source: str) -> dict[str, Any]:
    """Envelope for a source with no completed collection yet."""
    return {
        "source": source,
        "ok": False,
        "stale": True,
        "error": "no collection has completed yet",
        "timestamp": utc_now_iso(),
        "data": None,
    }


class Sampler:
    def __init__(self, collectors: list[Collector], store: HistoryStore,
                 interval_s: float = 5.0, retention_days: int = 7,
                 broadcaster: Broadcaster | None = None) -> None:
        self.collectors = collectors
        self.store = store
        self.interval_s = interval_s
        self.retention_days = retention_days
        #: SSE fan-out; ``None`` keeps the sampler standalone (tests, tools)
        self.broadcaster = broadcaster
        #: source name -> latest source result object (decision 5.4 envelope)
        self.latest: dict[str, dict[str, Any]] = {}
        #: source name -> consecutive ticks that came back not-ok
        self.consecutive_failures: dict[str, int] = {}
        self.ticks = 0
        #: ticks lost to an unexpected error (persist/prune/collector crash)
        self.errors = 0
        #: ticks that outlasted the interval (see run(); ahd-2zr.13)
        self.slow_ticks = 0
        #: source names warned about for having no history table (ahd-2zr.6)
        self._unpersisted: set[str] = set()
        self._last_tick: float | None = None  # time.monotonic()
        self._task: asyncio.Task | None = None

    # -- lifecycle -----------------------------------------------------------

    def start(self) -> None:
        """Start the loop, restarting it if a previous task exited."""
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self.run(), name="halo-sampler")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None

    def age_seconds(self) -> float | None:
        """Seconds since the last completed tick; ``None`` before the first."""
        return None if self._last_tick is None else time.monotonic() - self._last_tick

    # -- loop ----------------------------------------------------------------

    async def run(self) -> None:
        tick = 0
        while True:
            await asyncio.sleep(self.interval_s)
            started = time.monotonic()
            try:
                await self.collect_once()
                tick += 1
                if tick % _PRUNE_EVERY_N_TICKS == 0:
                    await asyncio.to_thread(self.store.prune, self.retention_days)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - a dead sampler is worse than a noisy one
                self.errors += 1
                log.exception("sampler tick failed; continuing")
            # The loop is serial by construction, so a slow upstream delays the
            # next tick instead of overlapping it (ahd-2zr.13). That is the safe
            # failure mode, but it is invisible unless it is measured: once a
            # tick costs more than the interval, the cadence is duty-cycled and
            # history starts falling behind in wall-clock terms.
            elapsed = time.monotonic() - started
            if elapsed > self.interval_s:
                self.slow_ticks += 1
                log.warning(
                    "tick took %.2fs, longer than the %.2fs interval; sampling is duty-cycled",
                    elapsed,
                    self.interval_s,
                )

    async def collect_once(self) -> None:
        """One poll round: collect all sources, cache results, persist samples."""
        results = await asyncio.gather(
            *(c.collect() for c in self.collectors), return_exceptions=True
        )
        for collector, result in zip(self.collectors, results, strict=True):
            name = collector.name
            if isinstance(result, BaseException):
                # Collectors swallow their own errors; this is a belt-and-
                # braces guard against a buggy/custom collector.
                log.exception("collector %s crashed", name, exc_info=result)
                result = {
                    "source": name,
                    "ok": False,
                    "stale": True,
                    "error": f"collector crashed: {result!r}",
                    "timestamp": utc_now_iso(),
                    "data": None,
                }
            self._track(name, result)
            self.latest[name] = result
            if result.get("ok") and result.get("data") is not None:
                try:
                    await asyncio.to_thread(self._persist, name, result)
                except Exception:  # noqa: BLE001
                    self.errors += 1
                    log.exception("could not persist %s sample; history falls behind", name)
        self.ticks += 1
        self._last_tick = time.monotonic()
        self._publish()

    def _publish(self) -> None:
        """Push this tick's snapshot to the SSE broadcaster (ahd-zml).

        Wrapped for the same reason as persist/prune (ahd-2zr.1): a stream
        fault counts as a tick error and is logged, but must never kill the
        loop or starve the REST endpoints of their cached envelopes.
        """
        if self.broadcaster is None:
            return
        try:
            self.broadcaster.publish(self.snapshot_payload())
        except Exception:  # noqa: BLE001
            self.errors += 1
            log.exception("stream publish failed; this tick was not fanned out")

    def snapshot_payload(self) -> dict[str, Any]:
        """Build the ``StreamSnapshot`` payload for the current state.

        One envelope per source in registry order, so panels see a
        consistent set (decision 5.1 as amended by ahd-zml). Serialisation
        and validation belong to the endpoint, not here.
        """
        return {
            "tick": self.ticks,
            "time": utc_now_iso(),
            "sources": [
                self.latest.get(name) or not_collected_envelope(name)
                for name in SOURCE_NAMES
            ],
        }

    def _track(self, name: str, result: dict[str, Any]) -> None:
        """Update failure counters and log degradation/recovery edges only."""
        ok = bool(result.get("ok"))
        previous = self.latest.get(name)
        failures = self.consecutive_failures.get(name, 0)
        self.consecutive_failures[name] = 0 if ok else failures + 1
        if previous is None:
            if not ok:
                log.warning("source %s unavailable: %s", name, result.get("error"))
            return
        if bool(previous.get("ok")) and not ok:
            log.warning("source %s degraded: %s", name, result.get("error"))
        elif not bool(previous.get("ok")) and ok:
            log.info("source %s recovered after %d failed tick(s)", name, failures)

    # -- persistence ----------------------------------------------------------

    def _persist(self, source: str, result: dict[str, Any]) -> None:
        """Write one sample, stamped with the envelope's own time.

        Using the collection timestamp rather than "now at insert time"
        keeps history and the snapshot endpoint agreeing about when a
        reading happened — a slow upstream used to shift every series
        backwards by up to the collector timeout (ahd-2zr.12).

        The column mapping belongs to the registry, not this module, so a new
        source needs no edit here (ahd-2zr.6). A source with no entry is still
        served by the API but has no history: a configuration mistake worth
        naming once instead of a silent gap.
        """
        if source not in SOURCES:
            if source not in self._unpersisted:
                self._unpersisted.add(source)
                log.warning(
                    "source %s has no entry in tables.SOURCES; its data is served "
                    "but not recorded in history",
                    source,
                )
            return
        t = iso_to_epoch(result.get("timestamp"))
        if t is None:
            t = epoch_now()
        self.store.insert(source, t, result["data"])
