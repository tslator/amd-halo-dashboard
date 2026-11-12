"""Specification-object tests (beads ahd-2zr.1, ahd-2zr.11, ahd-2zr.18).

These rules used to be reachable only through the API or a database; as
predicate objects they are testable on their own, which is the point.
"""

import pytest
from halo_dashboard.specs import (
    DEFAULT_HISTORY_POLICY,
    WINDOW_SECONDS,
    FreshnessSpec,
    HistoryPolicy,
    HistorySpec,
    Window,
    freshness_for_interval,
)
from halo_dashboard.tables import SOURCES, MemorySample
from halo_dashboard.timeutils import epoch_now, iso_of_epoch, iso_to_epoch, utc_now_iso


def envelope_at(offset_s: int) -> dict:
    return {"source": "memory", "ok": True, "stale": False, "error": None,
            "timestamp": utc_now_iso(offset_s), "data": {}}


# -- FreshnessSpec -------------------------------------------------------------


def test_window_vocabulary_is_consistent():
    assert set(WINDOW_SECONDS) == set(Window.__args__)


def test_fresh_envelope_satisfies():
    spec = FreshnessSpec(max_age_s=15)
    env = envelope_at(0)
    assert spec.is_satisfied_by(env)
    assert 0 <= spec.age_seconds(env) <= 1


def test_old_envelope_fails_freshness():
    spec = FreshnessSpec(max_age_s=15)
    assert not spec.is_satisfied_by(envelope_at(-60))


def test_unparseable_timestamp_is_not_fresh():
    spec = FreshnessSpec(max_age_s=15)
    for bad in ({"timestamp": "not a time"}, {"timestamp": None}, {}):
        assert spec.age_seconds(bad) is None
        assert not spec.is_satisfied_by(bad)


def test_freshness_scales_with_sampling_interval():
    assert freshness_for_interval(5).max_age_s == 15
    assert freshness_for_interval(30).max_age_s == 90
    assert freshness_for_interval(0.1).max_age_s == 1.0  # floor, never sub-second


# -- HistoryPolicy --------------------------------------------------------------


@pytest.mark.parametrize("window", sorted(WINDOW_SECONDS))
def test_bounds_span_the_window(window):
    now = epoch_now()
    start, cutoff = DEFAULT_HISTORY_POLICY.bounds(window, now)
    assert cutoff - start == WINDOW_SECONDS[window] - DEFAULT_HISTORY_POLICY.downsample_after_s
    assert now - start == WINDOW_SECONDS[window]


def test_unknown_window_is_a_clear_error():
    with pytest.raises(ValueError, match="unknown history window"):
        DEFAULT_HISTORY_POLICY.bounds("10y", epoch_now())


def test_one_hour_window_has_no_bucket_region():
    """For a 1 h window everything is raw: cutoff is at or before start."""
    now = epoch_now()
    start, cutoff = DEFAULT_HISTORY_POLICY.bounds("1h", now)
    assert cutoff <= start


def test_coverage_threshold_derives_from_interval():
    policy = HistoryPolicy()
    assert policy.expected_rows_per_bucket(5.0) == 12
    assert policy.min_rows_per_bucket(5.0) == 6
    assert policy.expected_rows_per_bucket(10.0) == 6
    assert policy.min_rows_per_bucket(10.0) == 3
    assert policy.min_rows_per_bucket(0.0) >= 1  # degenerate interval stays sane


def test_coverage_threshold_is_configurable():
    strict = HistoryPolicy(min_coverage=1.0)
    assert strict.min_rows_per_bucket(5.0) == 12


def test_iso_round_trip_is_stable():
    """The store stores epoch seconds and renders ISO; both must agree."""
    epoch = epoch_now()
    iso = iso_of_epoch(epoch)
    assert iso.endswith("Z")
    assert iso_to_epoch(iso) == epoch


# -- HistorySpec (statement rendering, ahd-2zr.5/.15) -------------------------


def memory_spec(window="6h", **overrides):
    return HistorySpec(source=SOURCES["memory"], window=window,
                       sample_interval_s=5.0, now=NOW, **overrides)


NOW = 1_800_000_000  # fixed so the rendered SQL is deterministic


def test_aggregate_region_exists_only_past_the_raw_window():
    assert memory_spec("1h").aggregate_stmt() is None
    assert memory_spec("6h").aggregate_stmt() is not None


def test_aggregate_statement_groups_by_bucket_and_counts_rows():
    sql = str(memory_spec("7d").aggregate_stmt().compile())
    assert "GROUP BY" in sql and "count(*)" in sql
    assert "avg(memory_sample.used_bytes)" in sql
    # the coverage rule needs the row count, not just the means
    assert "count(*) AS n" in sql


def test_statements_reference_columns_not_interpolated_names():
    """Identifiers come from column objects, so quoting is the dialect's job.

    The old store built ``SELECT {cols} FROM {table}`` by hand; here the only
    values that reach the SQL string are bound parameters (ahd-2zr.15).
    """
    sql = str(memory_spec("6h").raw_stmt().compile())
    assert "memory_sample.used_bytes" in sql
    assert f"{NOW}" not in sql, "bounds must be bound parameters, not interpolated"
    assert ":t_1" in sql


def test_window_predicate_is_the_same_rule_in_python_and_sql():
    spec = memory_spec("6h")
    start, _ = spec.bounds()
    inside = MemorySample(t=start + 1)
    outside = MemorySample(t=start - 1)
    assert spec.is_satisfied_by(inside)
    assert not spec.is_satisfied_by(outside)
    assert not spec.is_satisfied_by({"used_bytes": 1})  # no timestamp at all


def test_bucket_region_is_decidable_from_the_value():
    spec = memory_spec("6h")
    _, cutoff = spec.bounds()
    assert spec.is_bucketed(cutoff - 1)
    assert not spec.is_bucketed(cutoff)
    assert not spec.is_bucketed(cutoff + 5)


def test_spec_uses_the_source_history_columns_only():
    sql = str(memory_spec("6h").aggregate_stmt().compile())
    assert "used_bytes" in sql
    assert "total_bytes" not in sql  # sampled, but not charted
