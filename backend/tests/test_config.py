"""Settings parsing tests (beads ahd-2zr.7, ahd-2zr.8, ahd-2zr.9, ahd-2zr.18).

A malformed ``/etc/default/halo-dashboard`` used to surface as a bare
``ValueError`` from ``float()`` during import, with no hint of which
variable was at fault.
"""

import pytest
from halo_dashboard.config import REPO_ROOT, Settings
from halo_dashboard.log import configure_logging


def test_defaults():
    s = Settings.from_env(env={})
    assert s.sample_interval_s == 5.0
    assert s.bind_port == 8777
    assert s.retention_days == 7
    assert s.log_level == "INFO"
    assert s.stream_heartbeat_s == 5.0
    assert s.max_streams == 8


def test_env_overrides():
    s = Settings.from_env(env={
        "HALO_HALOGEN_BASE_URL": "http://elsewhere:9",
        "HALO_DB_PATH": "/tmp/x.db",
        "HALO_SAMPLE_INTERVAL_S": "2.5",
        "HALO_BIND_HOST": "0.0.0.0",
        "HALO_BIND_PORT": "9000",
        "HALO_RETENTION_DAYS": "3",
        "HALO_LOG_LEVEL": "DEBUG",
        "HALO_STREAM_HEARTBEAT_S": "12.5",
        "HALO_MAX_STREAMS": "3",
    })
    assert s.halogen_base_url == "http://elsewhere:9"
    assert s.db_path == "/tmp/x.db"
    assert s.sample_interval_s == 2.5
    assert s.bind_host == "0.0.0.0"
    assert s.bind_port == 9000
    assert s.retention_days == 3
    assert s.log_level == "DEBUG"
    assert s.stream_heartbeat_s == 12.5
    assert s.max_streams == 3


def test_empty_env_value_falls_back_to_default():
    """systemd can hand over an empty assignment; that is not a crash."""
    assert Settings.from_env(env={"HALO_BIND_PORT": ""}).bind_port == 8777


@pytest.mark.parametrize(
    "key,bad",
    [
        ("HALO_SAMPLE_INTERVAL_S", "five"),
        ("HALO_BIND_PORT", "87aa"),
        ("HALO_RETENTION_DAYS", "7.5"),
        ("HALO_STREAM_HEARTBEAT_S", "fast"),
        ("HALO_MAX_STREAMS", "lots"),
    ],
)
def test_malformed_value_names_the_variable(key, bad):
    with pytest.raises(ValueError) as exc:
        Settings.from_env(env={key: bad})
    message = str(exc.value)
    assert key in message and repr(bad) in message


def test_non_positive_interval_rejected():
    for bad in ("0", "-1"):
        with pytest.raises(ValueError, match="positive"):
            Settings.from_env(env={"HALO_SAMPLE_INTERVAL_S": bad})


def test_non_positive_stream_knobs_rejected():
    for key in ("HALO_STREAM_HEARTBEAT_S", "HALO_MAX_STREAMS"):
        for bad in ("0", "-1"):
            with pytest.raises(ValueError, match="positive"):
                Settings.from_env(env={key: bad})


def test_bad_log_level_rejected():
    with pytest.raises(ValueError, match="HALO_LOG_LEVEL"):
        configure_logging("VERBOSE")


def test_relative_db_path_is_anchored_to_repo_root(tmp_path):
    """Starting from any cwd must not create a second database (ahd-2zr.8)."""
    s = Settings(db_path="backend/halo-dashboard.db")
    assert s.resolved_db_path == REPO_ROOT / "backend" / "halo-dashboard.db"
    assert s.resolved_db_path.is_absolute()


def test_absolute_db_path_untouched(tmp_path):
    path = tmp_path / "db.sqlite"
    assert Settings(db_path=str(path)).resolved_db_path == path


def test_cwd_does_not_move_the_database(tmp_path, monkeypatch):
    """The old default created backend/backend/*.db when run from backend/."""
    monkeypatch.chdir(tmp_path)  # a cwd with no backend/ directory
    assert Settings.from_env(env={}).resolved_db_path == REPO_ROOT / "backend" / "halo-dashboard.db"


def test_per_source_interval_overrides():
    """ahd-27i: HALO_SAMPLE_INTERVAL_<SOURCE>_S overrides one source only."""
    s = Settings.from_env(env={
        "HALO_SAMPLE_INTERVAL_S": "1",
        "HALO_SAMPLE_INTERVAL_MEMORY_S": "2",
        "HALO_SAMPLE_INTERVAL_INFERENCE_S": "5",
    })
    assert s.sample_interval_s == 1.0
    assert s.interval_for("memory") == 2.0
    assert s.interval_for("inference") == 5.0
    assert s.interval_for("cpu") == 1.0  # no override: global default
    assert Settings.from_env(env={}).source_interval_overrides == {}


def test_per_source_interval_rejects_bad_values():
    with pytest.raises(ValueError, match="HALO_SAMPLE_INTERVAL_MEMORY_S"):
        Settings.from_env(env={"HALO_SAMPLE_INTERVAL_MEMORY_S": "fast"})
    with pytest.raises(ValueError, match="positive"):
        Settings.from_env(env={"HALO_SAMPLE_INTERVAL_MEMORY_S": "0"})


def test_inference_interval_floor_rejects_sub_second():
    """Halogen /health runs a ~1s probe; sub-second polling is a config error."""
    with pytest.raises(ValueError, match="at least 1"):
        Settings.from_env(env={"HALO_SAMPLE_INTERVAL_INFERENCE_S": "0.5"})
