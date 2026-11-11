"""SQLite history store (bead ahd-efk, decisions 4.1–4.3).

Single-file SQLite DB in WAL mode; survives restarts by simply reopening
the file (decision 4.2 accepts small losses across restarts). Samples are
written by the sampler every 5 s; points older than ~1 h are downsampled
to per-minute means at query time (decision 4.2); rows older than the
retention window (7 days) are pruned.

Timestamps are stored as integer epoch seconds (UTC) and rendered as
ISO-8601 ``Z`` strings at the API boundary (decision 5.3).

Connections are opened per operation: the sampler writes from the event
loop while FastAPI sync endpoints read from threadpool threads, and WAL
mode supports one writer + concurrent readers without locking pain at
this scale (1–2 clients, one sample per 5 s).
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

WINDOW_SECONDS = {"1h": 3600, "6h": 6 * 3600, "24h": 24 * 3600, "7d": 7 * 24 * 3600}
DOWNSAMPLE_AFTER_S = 3600  # points older than ~1 h become per-minute means

# Columns whose averaged values must stay integers in the API shape.
_INT_COLUMNS = {
    "used_bytes", "total_bytes", "model_allocated_bytes", "in_flight",
    "gtt_used_bytes", "model_gpu_bytes",
    "dram_read_mb_per_s", "dram_write_mb_per_s",
}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS memory_sample (
    t                     INTEGER NOT NULL,
    used_bytes            INTEGER,
    total_bytes           INTEGER,
    model_allocated_bytes INTEGER,
    gtt_used_bytes        INTEGER,
    model_gpu_bytes       INTEGER,
    dram_read_mb_per_s    INTEGER,
    dram_write_mb_per_s   INTEGER
);
CREATE INDEX IF NOT EXISTS idx_memory_sample_t ON memory_sample (t);
CREATE TABLE IF NOT EXISTS inference_sample (
    t                      INTEGER NOT NULL,
    prompt_tokens_per_s    REAL,
    generated_tokens_per_s REAL,
    kv_cache_usage_ratio   REAL,
    in_flight              INTEGER
);
CREATE INDEX IF NOT EXISTS idx_inference_sample_t ON inference_sample (t);
"""

# Columns added after the first schema (ahd-krq); ALTER-ed in when an
# existing DB predates them (SQLite has no IF NOT EXISTS for ADD COLUMN).
_MEMORY_MIGRATION_COLUMNS = {
    "gtt_used_bytes": "INTEGER",
    "model_gpu_bytes": "INTEGER",
    "dram_read_mb_per_s": "INTEGER",
    "dram_write_mb_per_s": "INTEGER",
}


def _iso(epoch_s: int) -> str:
    return (
        datetime.fromtimestamp(epoch_s, tz=timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _epoch_now() -> int:
    return int(datetime.now(timezone.utc).timestamp())


class HistoryStore:
    def __init__(self, path: str | Path) -> None:
        self.path = str(path)
        parent = str(Path(self.path).parent)
        if parent not in ("", "."):
            Path(parent).mkdir(parents=True, exist_ok=True)
        with self._conn() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(_SCHEMA)
            self._migrate(conn)

    @staticmethod
    def _migrate(conn: sqlite3.Connection) -> None:
        """Add memory_sample columns introduced after the DB was created."""
        existing = {row[1] for row in conn.execute("PRAGMA table_info(memory_sample)")}
        for name, decl in _MEMORY_MIGRATION_COLUMNS.items():
            if name not in existing:
                conn.execute(f"ALTER TABLE memory_sample ADD COLUMN {name} {decl}")

    def _conn(self) -> sqlite3.Connection:
        return sqlite3.connect(self.path)

    # -- writes ------------------------------------------------------------

    def insert_memory(self, t: int, used_bytes: int | None, total_bytes: int | None,
                      model_allocated_bytes: int | None, *,
                      gtt_used_bytes: int | None = None,
                      model_gpu_bytes: int | None = None,
                      dram_read_mb_per_s: int | None = None,
                      dram_write_mb_per_s: int | None = None) -> None:
        with self._conn() as conn:
            conn.execute(
                "INSERT INTO memory_sample (t, used_bytes, total_bytes,"
                " model_allocated_bytes, gtt_used_bytes, model_gpu_bytes,"
                " dram_read_mb_per_s, dram_write_mb_per_s)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (t, used_bytes, total_bytes, model_allocated_bytes,
                 gtt_used_bytes, model_gpu_bytes, dram_read_mb_per_s,
                 dram_write_mb_per_s),
            )

    def insert_inference(self, t: int, prompt_tokens_per_s: float | None,
                         generated_tokens_per_s: float | None,
                         kv_cache_usage_ratio: float | None, in_flight: int | None) -> None:
        with self._conn() as conn:
            conn.execute(
                "INSERT INTO inference_sample (t, prompt_tokens_per_s, generated_tokens_per_s,"
                " kv_cache_usage_ratio, in_flight) VALUES (?, ?, ?, ?, ?)",
                (t, prompt_tokens_per_s, generated_tokens_per_s, kv_cache_usage_ratio, in_flight),
            )

    def prune(self, retention_days: int = 7) -> None:
        cutoff = _epoch_now() - retention_days * 24 * 3600
        with self._conn() as conn:
            conn.execute("DELETE FROM memory_sample WHERE t < ?", (cutoff,))
            conn.execute("DELETE FROM inference_sample WHERE t < ?", (cutoff,))

    # -- reads ---------------------------------------------------------------

    def _query(self, table: str, columns: list[str], window: str) -> list[dict[str, Any]]:
        """Window query: raw points for the last hour, per-minute means older.

        Returns chronological points (oldest first) shaped as the OpenAPI
        *HistoryPoint* schemas.
        """
        now = _epoch_now()
        start = now - WINDOW_SECONDS[window]
        cutoff = now - DOWNSAMPLE_AFTER_S
        cols = ", ".join(columns)
        agg_cols = ", ".join(f"AVG({c}) AS {c}" for c in columns)
        with self._conn() as conn:
            old: list[tuple] = []
            if cutoff > start:  # window reaches past ~1 h → downsample the tail
                old = conn.execute(
                    f"SELECT (t / 60) * 60 AS bucket, {agg_cols} FROM {table}"
                    " WHERE t >= ? AND t < ? GROUP BY bucket ORDER BY bucket",
                    (start, cutoff),
                ).fetchall()
            fresh = conn.execute(
                f"SELECT t, {cols} FROM {table} WHERE t >= ? ORDER BY t",
                (max(start, cutoff),),
            ).fetchall()

        points: list[dict[str, Any]] = []
        for row in old + list(fresh):
            t, *vals = row
            point: dict[str, Any] = {"t": _iso(int(t))}
            for col, val in zip(columns, vals):
                if val is None:
                    point[col] = None
                elif col in _INT_COLUMNS:
                    point[col] = int(round(val))
                else:
                    point[col] = float(val) if isinstance(val, float) else val
            points.append(point)
        return points

    def memory_history(self, window: str) -> list[dict[str, Any]]:
        return self._query(
            "memory_sample",
            ["used_bytes", "model_allocated_bytes", "gtt_used_bytes",
             "model_gpu_bytes", "dram_read_mb_per_s", "dram_write_mb_per_s"],
            window,
        )

    def inference_history(self, window: str) -> list[dict[str, Any]]:
        return self._query(
            "inference_sample",
            ["prompt_tokens_per_s", "generated_tokens_per_s",
             "kv_cache_usage_ratio", "in_flight"],
            window,
        )
