"""Environment-driven configuration (decision 6.4: plain env vars, no secrets)."""

from __future__ import annotations

import os
from dataclasses import dataclass


@dataclass(frozen=True)
class Settings:
    """Runtime knobs. Every field is overridable via its HALO_* env var."""

    halogen_base_url: str = "http://amd-halo.local:8080"
    db_path: str = "backend/halo-dashboard.db"
    sample_interval_s: float = 5.0
    bind_host: str = "127.0.0.1"
    bind_port: int = 8777
    retention_days: int = 7

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> "Settings":
        e = os.environ if env is None else env
        return cls(
            halogen_base_url=e.get("HALO_HALOGEN_BASE_URL", cls.halogen_base_url),
            db_path=e.get("HALO_DB_PATH", cls.db_path),
            sample_interval_s=float(e.get("HALO_SAMPLE_INTERVAL_S", cls.sample_interval_s)),
            bind_host=e.get("HALO_BIND_HOST", cls.bind_host),
            bind_port=int(e.get("HALO_BIND_PORT", cls.bind_port)),
            retention_days=int(e.get("HALO_RETENTION_DAYS", cls.retention_days)),
        )
