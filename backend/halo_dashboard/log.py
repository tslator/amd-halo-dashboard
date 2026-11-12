"""Logging setup (bead ahd-2zr.2).

The backend shipped with no logging at all: every failure was observable
only through the API body, which holds just the *latest* error and is
overwritten every 5 s, so a collector failing for six days was
indistinguishable from one failing for five seconds.

Under systemd the unit already routes stdout/stderr to the journal with
``SyslogIdentifier=halo-dashboard-backend``, and under ``uvicorn`` the
root logger already has handlers, so all this does is set the level of
the ``halo_dashboard`` logger tree and add a fallback handler for bare
``python -m halo_dashboard.main`` runs.
"""

from __future__ import annotations

import logging
import os

LOGGER_NAME = "halo_dashboard"

#: Third-party loggers that are noise at INFO for a two-client LAN app.
_QUIET = ("httpx", "httpcore", "http.client", "uvicorn.access")


def _resolve_level(level: str | None) -> int:
    raw = (level or os.environ.get("HALO_LOG_LEVEL", "INFO")).upper()
    resolved = logging.getLevelName(raw)
    if not isinstance(resolved, int):
        raise ValueError(f"HALO_LOG_LEVEL={raw!r} is not a logging level name")
    return resolved


def configure_logging(level: str | None = None) -> logging.Logger:
    """Set the backend's log level; idempotent, safe to call per app."""
    resolved = _resolve_level(level)
    log = logging.getLogger(LOGGER_NAME)
    log.setLevel(resolved)
    if not logging.getLogger().handlers:  # standalone run: no uvicorn config
        logging.basicConfig(
            level=resolved,
            format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        )
    for noisy in _QUIET:
        logging.getLogger(noisy).setLevel(max(resolved, logging.WARNING))
    return log


def get_logger(suffix: str) -> logging.Logger:
    """Child logger for a component: ``get_logger("sampler")``."""
    return logging.getLogger(f"{LOGGER_NAME}.{suffix}")
