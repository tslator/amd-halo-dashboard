"""Environment-driven configuration (decision 6.4: plain env vars, no secrets).

Every knob is a ``HALO_*`` environment variable. Parsing is explicit and
fails with the offending variable named, because under systemd these come
from ``/etc/default/halo-dashboard`` and a bare ``ValueError`` from
``float()`` at import time gave no clue which line was wrong (ahd-2zr.9).

Relative ``db_path`` values resolve against the repository root rather
than the working directory: the old default (``backend/halo-dashboard.db``)
silently created a second database at ``backend/backend/...`` whenever the
app was started from ``backend/`` (ahd-2zr.8).
"""

from __future__ import annotations

import os
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

#: ``backend/halo_dashboard/config.py`` -> repository root.
REPO_ROOT = Path(__file__).resolve().parents[2]

DEFAULT_DB_PATH = "backend/halo-dashboard.db"

#: knobs where a non-positive value is a config error, not a policy choice
_POSITIVE_KEYS = ("HALO_SAMPLE_INTERVAL_S", "HALO_STREAM_HEARTBEAT_S", "HALO_MAX_STREAMS")


def _typed(e: dict[str, str], key: str, default: Any, cast: Callable[[str], Any], what: str) -> Any:
    """Read one env var, cast it, and name it in the error when that fails."""
    raw = e.get(key)
    if raw is None or raw == "":
        return default
    try:
        value = cast(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{key}={raw!r} is not {what}") from exc
    if key in _POSITIVE_KEYS and value <= 0:
        unit = " of seconds" if key.endswith("_S") else ""
        raise ValueError(f"{key}={raw!r} must be a positive number{unit}")
    return value


@dataclass(frozen=True)
class Settings:
    """Runtime knobs. Every field is overridable via its ``HALO_*`` env var."""

    halogen_base_url: str = "http://amd-halo.local:8080"
    db_path: str = DEFAULT_DB_PATH
    sample_interval_s: float = 5.0
    bind_host: str = "127.0.0.1"
    bind_port: int = 8777
    retention_days: int = 7
    log_level: str = "INFO"
    #: SSE heartbeat interval: a ``: ping`` is emitted when a subscriber
    #: has seen no snapshot for this long (ahd-zml).
    stream_heartbeat_s: float = 5.0
    #: concurrent SSE streams allowed before the endpoint answers 503
    max_streams: int = 8

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> Settings:
        e = os.environ if env is None else env
        return cls(
            halogen_base_url=e.get("HALO_HALOGEN_BASE_URL", cls.halogen_base_url),
            db_path=e.get("HALO_DB_PATH", cls.db_path),
            sample_interval_s=_typed(
                e, "HALO_SAMPLE_INTERVAL_S", cls.sample_interval_s, float, "a number"
            ),
            bind_host=e.get("HALO_BIND_HOST", cls.bind_host),
            bind_port=_typed(e, "HALO_BIND_PORT", cls.bind_port, int, "an integer port"),
            retention_days=_typed(
                e, "HALO_RETENTION_DAYS", cls.retention_days, int, "an integer number of days"
            ),
            log_level=e.get("HALO_LOG_LEVEL", cls.log_level),
            stream_heartbeat_s=_typed(
                e, "HALO_STREAM_HEARTBEAT_S", cls.stream_heartbeat_s, float, "a number"
            ),
            max_streams=_typed(e, "HALO_MAX_STREAMS", cls.max_streams, int, "an integer"),
        )

    @property
    def resolved_db_path(self) -> Path:
        """Absolute database path, independent of the current directory."""
        path = Path(self.db_path).expanduser()
        return path if path.is_absolute() else REPO_ROOT / path
