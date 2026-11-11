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

from datetime import datetime, timezone
from typing import Any, Protocol, runtime_checkable


def utc_now_iso() -> str:
    """ISO-8601 UTC timestamp with a trailing Z (decision 5.3)."""
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


@runtime_checkable
class Collector(Protocol):
    """Common interface so collectors can be swapped or faked in tests."""

    name: str

    async def collect(self) -> dict[str, Any]:
        """Return the current source result object (never raises)."""
        ...


class LastGoodMixin:
    """Bookkeeping for the last-good/degraded envelope shared by collectors."""

    name: str = "unknown"
    _last_good: dict[str, Any] | None = None
    _last_good_ts: str | None = None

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
