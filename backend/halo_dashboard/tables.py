"""One declaration per source: table, columns, and payload mapping (ahd-2zr.5).

Before this, a new history column had to be written down six times — the
``CREATE TABLE`` text, the ``_MEMORY_MIGRATION_COLUMNS`` dict, ``_INT_COLUMNS``,
the history column list, the ``_persist`` kwargs and the collector payload —
and forgetting one produced a silently missing series. Here a source is one
SQLModel class plus one ``history`` tuple: the class is the table definition,
the type coercion source (``int`` columns round, ``float`` columns don't) and
the set of keys persisted from a collector payload.

Why ``rowid`` as the primary key: SQLAlchemy requires one, ``t`` is not unique
by construction (two sources share seconds, and a retried tick can repeat
one), and SQLite already gives every table an implicit ``rowid``. Mapping that
name instead of adding a synthetic ``id`` means the deployed databases need no
rebuild — ``SELECT rowid`` already works on the tables the old raw-sqlite3
layer created (ahd-2zr.4).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import Column, Index
from sqlalchemy import types as sa_types
from sqlmodel import Field, SQLModel

#: Names SQLite treats as the implicit rowid alias. A column with one of these
#: names must never be ALTER-ed onto an existing table: it would create a real
#: column that shadows the rowid and silently breaks inserts.
IMPLICIT_ROWID_NAMES = ("rowid", "oid", "_rowid_")


class Sample(SQLModel):
    """Shared shape of a history row: the implicit rowid plus the sample time.

    ``t`` is epoch seconds (UTC), rendered as ISO-8601 at the API boundary
    (decision 5.3).
    """

    rowid: int | None = Field(default=None, primary_key=True)
    t: int


class MemorySample(Sample, table=True):
    """Unified-memory sample. Field names mirror the spike-1 meminfo series."""

    __tablename__ = "memory_sample"
    # Explicit names keep the indexes identical to the ones the pre-SQLModel
    # schema created, so upgraded databases do not gain duplicates.
    __table_args__ = (Index("idx_memory_sample_t", "t"),)

    used_bytes: int | None = None
    total_bytes: int | None = None
    model_allocated_bytes: int | None = None
    gtt_used_bytes: int | None = None
    model_gpu_bytes: int | None = None
    dram_read_mb_per_s: int | None = None
    dram_write_mb_per_s: int | None = None


class CpuSample(Sample, table=True):
    """CPU utilisation sample; field names mirror the cpu collector payload."""

    __tablename__ = "cpu_sample"
    __table_args__ = (Index("idx_cpu_sample_t", "t"),)

    total_pct: float | None = None
    core_avg_pct: float | None = None
    core_min_pct: float | None = None
    core_max_pct: float | None = None


class TempSample(Sample, table=True):
    """Temperature sample (bead ahd-88y.3).

    Column names are the *history* names (``cpu_c``/``gpu_c``/``ssd_c``);
    the collector payload uses longer snapshot keys, mapped via
    ``SourceSpec.payload_keys`` below. ``ssd_c`` is nullable by design:
    the nvme sensor is best-effort.
    """

    __tablename__ = "temp_sample"
    __table_args__ = (Index("idx_temp_sample_t", "t"),)

    cpu_c: float | None = None
    gpu_c: float | None = None
    ssd_c: float | None = None


class PowerSample(Sample, table=True):
    """Package-power sample (bead ahd-88y.3).

    Only the watts value is persisted; the collector's ``power_source``
    marker (which hwmon file answered) is a snapshot-only extra, per the
    CPU precedent.
    """

    __tablename__ = "power_sample"
    __table_args__ = (Index("idx_power_sample_t", "t"),)

    package_w: float | None = None


class DiskSample(Sample, table=True):
    """Disk I/O sample (bead ahd-zn1.2).

    Only the charted rates are persisted; the inventory part of the
    collector payload (``disks`` and the snapshot-only diagnostics
    ``inflight``/``await_*_ms``) is snapshot-only, per the power precedent.
    """

    __tablename__ = "disk_sample"
    __table_args__ = (Index("idx_disk_sample_t", "t"),)

    read_bytes_per_s: float | None = None
    write_bytes_per_s: float | None = None
    util_pct: float | None = None
    read_iops: float | None = None
    write_iops: float | None = None


class InferenceSample(Sample, table=True):
    """Halogen runtime sample; field names mirror the spike-2 series."""

    __tablename__ = "inference_sample"
    __table_args__ = (Index("idx_inference_sample_t", "t"),)

    prompt_tokens_per_s: float | None = None
    generated_tokens_per_s: float | None = None
    kv_cache_usage_ratio: float | None = None
    in_flight: int | None = None


@dataclass(frozen=True)
class SourceSpec:
    """How one collector payload becomes history rows.

    ``history``
        Columns the ``/history`` endpoint exposes, in response order. It is a
        subset of the model's columns: ``total_bytes`` is sampled but not
        charted, which used to be invisible duplication.

    ``payload_keys``
        Column -> collector payload key, for the sources whose payload names
        differ from their history names (temperature, power — ahd-88y.3).
        Columns not listed read the payload key of the same name.

    Everything else derives from the model: the persisted key set is every
    data column (payload keys absent from the model are ignored, model columns
    absent from the payload are stored NULL), and integer rounding follows the
    annotated Python type.
    """

    name: str
    model: type[Sample]
    history: tuple[str, ...]
    payload_keys: dict[str, str] = field(default_factory=dict)

    @property
    def table(self) -> str:
        return self.model.__tablename__

    @property
    def columns(self) -> tuple[Column, ...]:
        """Model columns in declaration order, excluding rowid and ``t``."""
        return tuple(
            c for c in self.model.__table__.columns
            if c.name not in ("rowid", "t")
        )

    @property
    def persisted(self) -> tuple[str, ...]:
        return tuple(c.name for c in self.columns)

    @property
    def history_columns(self) -> tuple[Column, ...]:
        return tuple(self.model.__table__.c[name] for name in self.history)

    @property
    def time_column(self) -> Column:
        return self.model.__table__.c.t

    @property
    def int_columns(self) -> frozenset[str]:
        """Columns whose averaged values stay integers in the API shape.

        Derived from the SQLAlchemy column type, so the OpenAPI ``integer``
        fields stay integers after ``AVG`` returns a float — the old
        hand-maintained ``_INT_COLUMNS`` set, but impossible to forget.
        """
        return frozenset(c.name for c in self.columns if isinstance(c.type, sa_types.Integer))

    def coerce(self, column: str, value: Any) -> Any:
        """Render a raw (possibly averaged) value for the API."""
        if value is None:
            return None
        return int(round(value)) if column in self.int_columns else float(value)

    def payload_key(self, column: str) -> str:
        """The collector payload key this column reads from."""
        return self.payload_keys.get(column, column)

    def row_from_payload(self, t: int, payload: dict[str, Any]) -> Sample:
        """Build a row from a collector payload; unknown keys are ignored."""
        return self.model(
            t=t, **{name: payload.get(self.payload_key(name)) for name in self.persisted}
        )

    def missing_history_columns(self) -> tuple[str, ...]:
        return tuple(name for name in self.history if name not in self.persisted)


#: The source registry. Adding a source means a SQLModel class and one entry
#: here; the store, the sampler and ``/health`` all follow automatically
#: (ahd-2zr.6).
SOURCES: dict[str, SourceSpec] = {
    "memory": SourceSpec(
        name="memory",
        model=MemorySample,
        history=(
            "used_bytes", "model_allocated_bytes", "gtt_used_bytes",
            "model_gpu_bytes", "dram_read_mb_per_s", "dram_write_mb_per_s",
        ),
    ),
    "inference": SourceSpec(
        name="inference",
        model=InferenceSample,
        history=(
            "prompt_tokens_per_s", "generated_tokens_per_s",
            "kv_cache_usage_ratio", "in_flight",
        ),
    ),
    "cpu": SourceSpec(
        name="cpu",
        model=CpuSample,
        history=(
            "total_pct", "core_avg_pct", "core_min_pct", "core_max_pct",
        ),
    ),
    "temperature": SourceSpec(
        name="temperature",
        model=TempSample,
        history=("cpu_c", "gpu_c", "ssd_c"),
        payload_keys={
            "cpu_c": "cpu_temp_c", "gpu_c": "gpu_temp_c", "ssd_c": "ssd_temp_c",
        },
    ),
    "power": SourceSpec(
        name="power",
        model=PowerSample,
        history=("package_w",),
        payload_keys={"package_w": "power_w"},
    ),
    "disk": SourceSpec(
        name="disk",
        model=DiskSample,
        history=("read_bytes_per_s", "write_bytes_per_s", "util_pct"),
    ),
}

#: API-visible source names, in display order (was a hand-maintained tuple in
#: ``main.py`` that could drift from what was actually persisted).
SOURCE_NAMES: tuple[str, ...] = tuple(SOURCES)


def _validate_registry() -> None:
    """Fail at import if a declaration is inconsistent."""
    for spec in SOURCES.values():
        missing = spec.missing_history_columns()
        if missing:
            raise RuntimeError(
                f"source {spec.name}: history columns {missing} are not columns of "
                f"{spec.model.__name__}"
            )


_validate_registry()
