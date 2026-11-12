"""SSE fan-out (bead ahd-zml.2).

A separate module so the sampler can publish snapshots without knowing
anything about the server, and so the fan-out policy is testable on its
own. Each connected ``GET /api/v1/stream`` client holds one bounded
queue; the sampler tick pushes to all of them synchronously.

The queue is deliberately tiny (default 2) and overflow drops the
*oldest* pending snapshot: a stalled client (dead proxy, wedged browser
tab) must never slow a sampler tick, and for a live dashboard the newest
snapshot is always the one worth delivering.
"""

from __future__ import annotations

import asyncio
import contextlib
from typing import Any

#: Snapshots buffered per subscriber before the oldest is dropped.
DEFAULT_QUEUE_MAXSIZE = 2


class Broadcaster:
    """Fan-out of snapshot payloads to SSE subscribers (drop-oldest)."""

    def __init__(self, queue_maxsize: int = DEFAULT_QUEUE_MAXSIZE) -> None:
        self._queue_maxsize = queue_maxsize
        self._queues: set[asyncio.Queue[dict[str, Any]]] = set()

    @property
    def count(self) -> int:
        """Open streams currently attached (``/health`` reports this)."""
        return len(self._queues)

    def subscribe(self) -> asyncio.Queue[dict[str, Any]]:
        """Attach a new subscriber and return its queue."""
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=self._queue_maxsize)
        self._queues.add(queue)
        return queue

    def unsubscribe(self, queue: asyncio.Queue[dict[str, Any]]) -> None:
        """Detach a subscriber. Idempotent: called from ``finally`` blocks."""
        self._queues.discard(queue)

    def publish(self, payload: dict[str, Any]) -> None:
        """Push one snapshot to every subscriber, never blocking.

        ``put_nowait`` with drop-oldest on overflow: the tick that finds a
        full queue replaces its oldest queued snapshot instead of waiting,
        so one slow consumer cannot delay the sampler loop or the other
        subscribers.
        """
        for queue in list(self._queues):
            try:
                queue.put_nowait(payload)
            except asyncio.QueueFull:
                with contextlib.suppress(asyncio.QueueEmpty):
                    queue.get_nowait()
                with contextlib.suppress(asyncio.QueueFull):
                    queue.put_nowait(payload)
