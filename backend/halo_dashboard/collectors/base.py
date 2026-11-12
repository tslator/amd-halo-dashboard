"""Collector interface + shared source-result helpers (decision 5.4).

Every collector exposes an async ``collect()`` that returns a complete
*source result object* per docs/openapi.yaml ``SourceStatus``:

    {"source": ..., "ok": bool, "stale": bool, "error": str | None,
     "timestamp": ISO-8601 UTC, "data": dict | None}

Collectors never raise to their caller: on failure they serve the last
good value with ``ok=false``/``stale=true``/``error`` set, and ``data``
is null only if the collector has *never* succeeded.
"""

from __future__ import annotations

from typing import Any, Protocol, runtime_checkable

from ..timeutils import utc_now_iso

__all__ = ["Collector", "LastGoodMixin", "utc_now_iso"]


@runtime_checkable
class Collector(Protocol):
    """Common interface so collectors can be swapped or faked in tests."""

    name: str
    #: seconds between collections of *this* source (ahd-27i); the sampler
    #: schedules by next-due time, so each collector defines its own cadence
    interval_s: float

    async def collect(self) -> dict[str, Any]:
        """Return the current source result object (never raises)."""
        ...


class LastGoodMixin:
    """Bookkeeping for the last-good/degraded envelope shared by collectors.

    State is per-instance and set in ``__init__`` (ahd-2zr.14): as
    class-level attributes these were the shared-mutable-default trap
    waiting to fire, and there was no way to reset a collector between
    tests. Subclasses must call ``super().__init__()``.
    """

    name: str = "unknown"
    #: default cadence; the app wiring overrides it from Settings (ahd-27i)
    interval_s: float = 5.0

    def __init__(self) -> None:
        self._last_good: dict[str, Any] | None = None
        self._last_good_ts: str | None = None

    def reset(self) -> None:
        """Forget everything (used by tests; never called in production)."""
        self._last_good = None
        self._last_good_ts = None

    def _success(self, data: dict[str, Any], ts: str) -> dict[str, Any]:
        self._last_good = data
        self._last_good_ts = ts
        return {
            "source": self.name,
            "ok": True,
            "stale": False,
            "error": None,
            "timestamp": ts,
            "data": data,
        }

    def _failure(self, error: str) -> dict[str, Any]:
        return {
            "source": self.name,
            "ok": False,
            "stale": True,
            "error": error,
            # Timestamp of the *last good* reading; now() if never succeeded.
            "timestamp": self._last_good_ts or utc_now_iso(),
            "data": self._last_good,
        }
