"""Named domain rules as specification objects (beads ahd-2zr.1, .11, .5).

Three rules used to be smeared across modules and could drift:

* *Is this source recent enough to call healthy?* — implicitly ``all(s["ok"])``
  in ``main.py``, with no notion of time at all, so a dead sampler kept
  reporting ``ok`` forever.
* *Which rows belong in a history window, and how are old ones collapsed?*
  — ``WINDOW_SECONDS`` in ``store.py`` versus a separate ``Literal`` in
  ``main.py``, plus an unenforced coverage question that let a minute with
  one good sample out of twelve render as a full-confidence data point.
* *Which columns does a source expose, and how are they averaged?* — six
  hand-maintained copies of the same field list (ahd-2zr.5, now owned by
  :mod:`.tables`).

Each rule is an object with a pure ``is_satisfied_by`` predicate plus, where it
makes sense, a renderer that turns it into a SQLAlchemy statement. The
predicate twin is what makes them specifications rather than query-builder
helpers: ``FreshnessSpec`` and ``HistorySpec.is_satisfied_by`` are testable
with no database and no event loop.

Scoped deliberately. A specification with one call site that is never composed
is ceremony, so there are exactly two composites here: ``HistorySpec`` (window
∩ bucket ∩ coverage, used by both history endpoints) and ``FreshnessSpec``
(used by ``/health`` and the sampler's stale flag).
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Literal

from sqlalchemy import Select, func, select

from .tables import SourceSpec
from .timeutils import epoch_now, iso_to_epoch

#: History windows, in seconds. The single source of truth for the window
#: vocabulary: the API's ``window`` query parameter and the store's bounds
#: both derive from these keys (ahd-2zr.11b).
WINDOW_SECONDS: dict[str, int] = {
    "1h": 3600,
    "6h": 6 * 3600,
    "24h": 24 * 3600,
    "7d": 7 * 24 * 3600,
}

Window = Literal["1h", "6h", "24h", "7d"]

# Guard against the Literal and the table drifting apart silently.
assert set(WINDOW_SECONDS) == set(Window.__args__), (  # noqa: S101
    "specs.Window and specs.WINDOW_SECONDS must list the same windows"
)


@dataclass(frozen=True)
class FreshnessSpec:
    """A source result is *fresh* when its data is at most ``max_age_s`` old.

    ``max_age_s`` is derived from the sampling cadence (3 ticks is the
    default) rather than hard-coded, so changing ``HALO_SAMPLE_INTERVAL_S``
    moves the health threshold with it.
    """

    max_age_s: float

    def age_seconds(self, envelope: dict[str, Any]) -> float | None:
        """Seconds since the envelope's timestamp; ``None`` if unparseable."""
        epoch = iso_to_epoch(envelope.get("timestamp"))
        if epoch is None:
            return None
        return float(epoch_now() - epoch)

    def is_satisfied_by(self, envelope: dict[str, Any]) -> bool:
        age = self.age_seconds(envelope)
        return age is not None and age <= self.max_age_s


@dataclass(frozen=True)
class HistoryPolicy:
    """How a history window is assembled: raw region, bucket region, gaps.

    ``downsample_after_s``
        Points older than this are collapsed (decision 4.2).
    ``bucket_s``
        Bucket width for the collapsed region.
    ``min_coverage``
        Fraction of a bucket's expected samples that must be present for
        the bucket's means to be reported at all. SQLite ``AVG`` ignores
        NULLs and failed polls insert *no row*, so without this a minute
        containing a single good sample out of twelve looks identical to
        a fully healthy minute — the opposite of the fail-soft contract
        (ahd-2zr.11a).
    """

    downsample_after_s: int = 3600
    bucket_s: int = 60
    min_coverage: float = 0.5

    def bounds(self, window: str, now: int) -> tuple[int, int]:
        """``(start, cutoff)`` for ``window``: raw region is ``>= cutoff``."""
        try:
            seconds = WINDOW_SECONDS[window]
        except KeyError as exc:
            raise ValueError(f"unknown history window {window!r}") from exc
        return now - seconds, now - self.downsample_after_s

    def expected_rows_per_bucket(self, sample_interval_s: float) -> int:
        """Rows a full bucket holds at ``sample_interval_s``.

        Callers must pass the *source's own* cadence (ahd-27i): with mixed
        intervals a 1 s source expects 60 rows per 60 s bucket, and feeding
        the wrong interval silently misjudges sparsity (ahd-2zr.11a).
        """
        return max(1, round(self.bucket_s / max(sample_interval_s, 1e-6)))

    def min_rows_per_bucket(self, sample_interval_s: float) -> int:
        expected = self.expected_rows_per_bucket(sample_interval_s)
        return max(1, math.ceil(expected * self.min_coverage))


#: The policy the store and the API run with (decision 4.2 + ahd-2zr.11).
DEFAULT_HISTORY_POLICY = HistoryPolicy()

#: Health treats a source as stale past this many sampling intervals.
HEALTH_MAX_AGE_TICKS = 3


def freshness_for_interval(sample_interval_s: float) -> FreshnessSpec:
    return FreshnessSpec(max_age_s=max(1.0, sample_interval_s * HEALTH_MAX_AGE_TICKS))


@dataclass(frozen=True)
class HistorySpec:
    """One history query, as a composable rule set: window ∩ bucket ∩ coverage.

    Rendered as **two** statements rather than one. A single ``GROUP BY
    CASE WHEN t < cutoff THEN bucket ELSE t END`` looks tempting, but it would
    average two samples that happen to land in the same second of the raw
    region — collapsing real data the client asked for at full resolution. So
    the collapsed region aggregates and the recent region stays per-row; the
    seam is exclusive (``t < cutoff`` vs ``t >= cutoff``) so a timestamp can
    never appear in both.

    ``is_satisfied_by`` is the storage-free twin: it answers the same question
    for an in-memory row, which is what makes the window rule testable without
    a database.
    """

    source: SourceSpec
    window: str = "1h"
    policy: HistoryPolicy = DEFAULT_HISTORY_POLICY
    sample_interval_s: float = 5.0
    now: int = field(default_factory=epoch_now)

    # -- rules ---------------------------------------------------------------

    def bounds(self) -> tuple[int, int]:
        """``(start, cutoff)``; rows at or after ``cutoff`` stay raw."""
        return self.policy.bounds(self.window, self.now)

    def min_rows(self) -> int:
        """Rows a collapsed bucket needs for its means to be reported."""
        return self.policy.min_rows_per_bucket(self.sample_interval_s)

    def is_bucketed(self, bucket: int) -> bool:
        """Is a returned bucket from the collapsed region (vs a raw second)?

        A bucketed value is always ``<= t < cutoff``; a raw point is its own
        timestamp, so ``>= cutoff``. That makes the region derivable from the
        value itself, with no extra column in the result.
        """
        return bucket < self.bounds()[1]

    def is_satisfied_by(self, sample: Any) -> bool:
        """Does this row fall inside the window? Works on a model row or a dict."""
        t = sample.get("t") if isinstance(sample, dict) else getattr(sample, "t", None)
        if t is None:
            return False
        return t >= self.bounds()[0]

    # -- rendering -----------------------------------------------------------

    def aggregate_stmt(self) -> Select | None:
        """Per-bucket means for the collapsed region, or ``None`` if empty.

        ``COUNT(*)`` is what makes the coverage rule expressible at all:
        ``AVG`` ignores NULLs and a failed poll inserts no row, so the row
        count is the only signal that a minute is mostly missing.
        """
        start, cutoff = self.bounds()
        if cutoff <= start:  # window is shorter than the raw region
            return None
        t = self.source.time_column
        bucket = ((t // self.policy.bucket_s) * self.policy.bucket_s).label("bucket")
        means = [
            func.avg(col).label(name)
            for name, col in zip(self.source.history, self.source.history_columns,
                                 strict=True)
        ]
        return (
            select(bucket, func.count().label("n"), *means)
            .where(t >= start, t < cutoff)
            .group_by(bucket)
            .order_by(bucket)
        )

    def raw_stmt(self) -> Select:
        """Unaggregated points for the recent region, oldest first."""
        start, cutoff = self.bounds()
        t = self.source.time_column
        cols = [col.label(name) for name, col in zip(
            self.source.history, self.source.history_columns, strict=True)]
        return (
            select(t.label("t"), *cols)
            .where(t >= max(start, cutoff))
            .order_by(t)
        )
