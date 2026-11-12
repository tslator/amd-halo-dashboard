"""Response models: the API contract as executable code (bead ahd-2zr.3).

``docs/openapi.yaml`` is the contract, but until now nothing enforced it:
endpoints returned bare ``dict[str, Any]`` and the generated docs were
disabled, so a collector key typo silently became an API change and the
hand-written contract tests could drift from the YAML in the other
direction while staying green.

These models mirror the YAML component-for-component (the temperature and
power shapes are ahead of the YAML here: docs/openapi.yaml gains them in
bead ahd-88y.4). The data payloads
use ``extra="forbid"`` on purpose: an unexpected key is a backend bug, and
failing loudly (500, logged) is better than FastAPI silently dropping the
field — decision 5.4 reserves 500 for exactly this class of fault.
``tests/test_openapi_contract.py`` checks these shapes against the YAML.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict


class _StrictPayload(BaseModel):
    """Payload whose field set is closed: unknown keys are a bug, not data."""

    model_config = ConfigDict(extra="forbid")


# -- envelopes -------------------------------------------------------------


class SourceStatus(BaseModel):
    """``SourceStatus`` in the spec: the common envelope (decision 5.4)."""

    source: str
    ok: bool
    stale: bool
    error: str | None = None
    timestamp: str


# -- memory ----------------------------------------------------------------


class MemoryData(_StrictPayload):
    """Unified-memory snapshot, all sizes in bytes."""

    total_bytes: int
    used_bytes: int
    available_bytes: int
    model_allocated_bytes: int | None = None
    model_file_backed_bytes: int | None = None
    model_anonymous_bytes: int | None = None
    model_split_error: str | None = None
    gtt_used_bytes: int | None = None
    gtt_total_bytes: int | None = None
    vram_used_bytes: int | None = None
    vram_total_bytes: int | None = None
    model_gpu_bytes: int | None = None
    dram_read_mb_per_s: int | None = None
    dram_write_mb_per_s: int | None = None


class MemoryResult(SourceStatus):
    data: MemoryData | None = None


class MemoryHistoryPoint(_StrictPayload):
    t: str
    used_bytes: int | None = None
    model_allocated_bytes: int | None = None
    gtt_used_bytes: int | None = None
    model_gpu_bytes: int | None = None
    dram_read_mb_per_s: int | None = None
    dram_write_mb_per_s: int | None = None


class MemoryHistoryResult(SourceStatus):
    window: str
    points: list[MemoryHistoryPoint]


# -- inference --------------------------------------------------------------


class InferenceData(_StrictPayload):
    """Halogen runtime snapshot (spike 2 field names)."""

    status: Literal["idle", "busy"]
    model: str | None = None
    version_api: str | None = None
    version_engine: str | None = None
    slots: int | None = None
    in_flight: int | None = None
    queued: int | None = None
    prompt_tokens_per_s: float | None = None
    generated_tokens_per_s: float | None = None
    prompt_tokens_total: int | None = None
    tokens_predicted_total: int | None = None
    requests_total: int | None = None
    kv_cache_tokens: int | None = None
    kv_cache_total_tokens: int | None = None
    kv_cache_usage_ratio: float | None = None
    prompt_cache_bytes: int | None = None


class InferenceResult(SourceStatus):
    data: InferenceData | None = None


class InferenceHistoryPoint(_StrictPayload):
    t: str
    prompt_tokens_per_s: float | None = None
    generated_tokens_per_s: float | None = None
    kv_cache_usage_ratio: float | None = None
    in_flight: int | None = None


class InferenceHistoryResult(SourceStatus):
    window: str
    points: list[InferenceHistoryPoint]


# -- cpu ----------------------------------------------------------------------


class CpuData(_StrictPayload):
    """CPU utilisation snapshot; percentages are 0–100 over the tick delta.

    All ``*_pct`` fields are null until the collector has a baseline
    (first poll after start or a core-count change), never an error.
    """

    core_count: int | None = None
    total_pct: float | None = None
    core_avg_pct: float | None = None
    core_min_pct: float | None = None
    core_max_pct: float | None = None
    user_pct: float | None = None
    system_pct: float | None = None
    iowait_pct: float | None = None
    steal_pct: float | None = None
    loadavg_1m: float | None = None
    loadavg_5m: float | None = None
    loadavg_15m: float | None = None
    freq_avg_mhz: float | None = None
    freq_max_mhz: float | None = None
    freq_min_mhz: float | None = None
    per_core_pct: list[float] | None = None


class CpuResult(SourceStatus):
    data: CpuData | None = None


class CpuHistoryPoint(_StrictPayload):
    t: str
    total_pct: float | None = None
    core_avg_pct: float | None = None
    core_min_pct: float | None = None
    core_max_pct: float | None = None


class CpuHistoryResult(SourceStatus):
    window: str
    points: list[CpuHistoryPoint]


# -- temperature --------------------------------------------------------------


class TempData(_StrictPayload):
    """Temperature snapshot, degC floats (collector payload keys).

    Nulls are valid states, not errors: ``gpu_temp_c`` is null on a host
    without amdgpu, ``ssd_temp_c`` whenever the nvme sensor is absent.
    """

    cpu_temp_c: float | None = None
    gpu_temp_c: float | None = None
    ssd_temp_c: float | None = None


class TempResult(SourceStatus):
    data: TempData | None = None


class TempHistoryPoint(_StrictPayload):
    t: str
    cpu_c: float | None = None
    gpu_c: float | None = None
    ssd_c: float | None = None


class TempHistoryResult(SourceStatus):
    window: str
    points: list[TempHistoryPoint]


# -- power --------------------------------------------------------------------


class PowerData(_StrictPayload):
    """Package-power snapshot (watts).

    ``power_source`` names the hwmon file that answered
    (``power1_average`` normally, ``power1_input`` as fallback); it is a
    snapshot-only diagnostic and never persisted (ahd-88y.3).
    """

    power_w: float | None = None
    power_source: str | None = None


class PowerResult(SourceStatus):
    data: PowerData | None = None


class PowerHistoryPoint(_StrictPayload):
    t: str
    package_w: float | None = None


class PowerHistoryResult(SourceStatus):
    window: str
    points: list[PowerHistoryPoint]


# -- disk ---------------------------------------------------------------------


class DiskPartition(_StrictPayload):
    """One partition of a disk (geometry plus filesystem usage).

    ``mountpoints`` is empty when the partition is not mounted; usage and
    inode counters are null when the filesystem is unknown or unreadable
    (best-effort, never degrades the source).
    """

    device: str
    start_bytes: int | None = None
    size_bytes: int | None = None
    mountpoints: list[str]
    fstype: str | None = None
    total_bytes: int | None = None
    used_bytes: int | None = None
    avail_bytes: int | None = None
    inodes_total: int | None = None
    inodes_used: int | None = None


class DiskInfo(_StrictPayload):
    """One physical disk and its nested partition table."""

    device: str
    model: str | None = None
    size_bytes: int
    rotational: bool
    removable: bool
    partitions: list[DiskPartition]


class DiskData(_StrictPayload):
    """Disk inventory plus block-device I/O rates.

    ``disks`` lists whole devices only, with partitions nested inside;
    the I/O fields are aggregate rates computed from ``/proc/diskstats``
    counter deltas between sampler ticks, so they are null until the
    collector has a baseline (first poll after start) — the CPU warm-up
    precedent, never an error.
    """

    disks: list[DiskInfo]
    read_bytes_per_s: float | None = None
    write_bytes_per_s: float | None = None
    read_iops: float | None = None
    write_iops: float | None = None
    util_pct: float | None = None
    inflight: int | None = None
    await_read_ms: float | None = None
    await_write_ms: float | None = None


class DiskResult(SourceStatus):
    data: DiskData | None = None


class DiskHistoryPoint(_StrictPayload):
    t: str
    read_bytes_per_s: float | None = None
    write_bytes_per_s: float | None = None
    util_pct: float | None = None


class DiskHistoryResult(SourceStatus):
    window: str
    points: list[DiskHistoryPoint]


# -- health -----------------------------------------------------------------


class SamplerHealth(BaseModel):
    """Sampler liveness, so ``status: ok`` means *fresh*, not *once worked*."""

    last_tick_age_s: float | None
    ticks: int
    errors: int
    #: open SSE streams on the broadcaster; makes stuck fan-out observable
    subscribers: int


class SourceHealth(BaseModel):
    source: str
    ok: bool
    stale: bool
    error: str | None = None
    age_s: float | None = None
    consecutive_failures: int = 0


class HealthResponse(BaseModel):
    status: Literal["ok", "degraded"]
    time: str
    sampler: SamplerHealth
    sources: list[SourceHealth]


# -- stream -----------------------------------------------------------------


class StreamSnapshot(BaseModel):
    """``data:`` payload of each SSE ``snapshot`` event (bead ahd-zml).

    A streaming response cannot declare a ``response_model``, so events are
    serialised *through* this model instead: a payload that fails
    validation is logged and dropped, never emitted malformed on the wire
    (the ahd-2zr.3 guarantee, carried over to the stream).
    """

    model_config = ConfigDict(extra="forbid")

    tick: int
    time: str
    sources: list[
        MemoryResult | InferenceResult | CpuResult | TempResult | PowerResult | DiskResult
    ]
