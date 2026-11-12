"""One clock for the backend (bead ahd-2zr.12).

Before this, "now" existed three times (``collectors.base.utc_now_iso``,
``store._epoch_now``/``store._iso`` and an inline copy in
``Sampler._persist``) and the copies disagreed: the sampler stamped rows
with its own clock while the API reported the envelope timestamp for the
same reading, so a slow upstream (the inference collector allows a 3 s
timeout) skewed history relative to the snapshot.

Everything that needs the current time goes through here. Timestamps are
whole-second UTC — the resolution the API exposes (decision 5.3) — so an
ISO string round-trips through :func:`iso_to_epoch` without drift.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta


def utc_now(offset_s: int = 0) -> datetime:
    """Timezone-aware UTC ``datetime``, truncated to whole seconds.

    ``offset_s`` shifts the result, which is how callers express "the last
    good reading was N seconds ago" without hand-rolling arithmetic.
    """
    return datetime.now(UTC).replace(microsecond=0) + timedelta(seconds=offset_s)


def utc_now_iso(offset_s: int = 0) -> str:
    """ISO-8601 UTC timestamp with a trailing ``Z`` (decision 5.3)."""
    return utc_now(offset_s).isoformat().replace("+00:00", "Z")


def epoch_now(offset_s: int = 0) -> int:
    """Current UTC time as integer epoch seconds."""
    return int(utc_now(offset_s).timestamp())


def iso_to_epoch(iso: str | None) -> int | None:
    """Parse an API timestamp back to epoch seconds; ``None`` if unusable.

    Accepts both the ``Z`` form the API emits and the ``+00:00`` form
    ``datetime.isoformat`` produces; naive input is assumed UTC.
    """
    if not iso:
        return None
    try:
        dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return int(dt.timestamp())


def iso_of_epoch(epoch_s: int) -> str:
    """Render epoch seconds as an API timestamp (inverse of the above)."""
    return (
        datetime.fromtimestamp(epoch_s, tz=UTC)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )
