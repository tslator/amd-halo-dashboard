"""SQLite history store (bead ahd-efk, decisions 4.1–4.3) on SQLModel.

Single-file SQLite DB in WAL mode; survives restarts by reopening the file
(decision 4.2 accepts small losses across restarts). The sampler writes on
each source's own cadence (default 5 s, per-source since ahd-27i), points
older than ~1 h are collapsed to per-minute means at query time, and rows
past the retention window are pruned.

Storage rules are not written down here. The schema and per-source field lists
come from :mod:`.tables`, the window/bucket/coverage rules from
:class:`.specs.HistorySpec`, and every statement is composed from SQLAlchemy
column objects — no table or column name is interpolated into SQL text anymore
(ahd-2zr.15).

Session discipline (ahd-2zr.4): ``Session`` is not thread-safe, and this app
writes from ``asyncio.to_thread`` while FastAPI's sync endpoints read from its
threadpool. So ``NullPool`` plus one session per operation inside the calling
thread, which is exactly the per-operation-connection behaviour the old raw
``sqlite3`` layer had. ``AsyncSession``/``aiosqlite`` were rejected: 0.2 Hz
writes do not justify the dependency.

Timestamps are integer epoch seconds in the DB and ISO-8601 ``Z`` strings at
the API boundary (decision 5.3).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from sqlalchemy import NullPool, create_engine, delete, event, inspect, text
from sqlmodel import Session, SQLModel

from .specs import DEFAULT_HISTORY_POLICY, HistoryPolicy, HistorySpec
from .tables import IMPLICIT_ROWID_NAMES, SOURCES, SourceSpec
from .timeutils import epoch_now, iso_of_epoch

#: How long a connection waits for the write lock before failing. Explicit
#: rather than leaning on the sqlite3 default of 5 s (ahd-2zr.10).
BUSY_TIMEOUT_MS = 5000


def _attach_pragmas(engine) -> None:
    """Apply WAL and busy_timeout to *every* connection, not just the first.

    WAL is persistent in the file, but busy_timeout is per-connection: without
    it, a reader that arrives while the sampler holds the write lock fails
    immediately with "database is locked" instead of waiting.
    """

    @event.listens_for(engine, "connect")
    def _configure(dbapi_conn, _record) -> None:  # pragma: no cover - dialect hook
        cursor = dbapi_conn.cursor()
        cursor.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.close()


class HistoryStore:
    """Append-only history for every source declared in :data:`.tables.SOURCES`."""

    def __init__(
        self,
        path: str | Path,
        *,
        policy: HistoryPolicy = DEFAULT_HISTORY_POLICY,
        sample_interval_s: float = 5.0,
        source_intervals: dict[str, float] | None = None,
    ) -> None:
        """``sample_interval_s`` is the default cadence; ``source_intervals``
        carries per-source overrides (ahd-27i). The coverage rule counts
        expected rows per bucket from the *source's own* interval — feeding
        it the wrong one silently misjudges bucket sparsity (ahd-2zr.11a)."""
        self.path = str(path)
        self.policy = policy
        self.sample_interval_s = sample_interval_s
        self.source_intervals = dict(source_intervals or {})
        parent = str(Path(self.path).parent)
        if parent not in ("", "."):
            Path(parent).mkdir(parents=True, exist_ok=True)
        self.engine = create_engine(
            f"sqlite:///{Path(self.path).resolve()}",
            poolclass=NullPool,
            connect_args={"check_same_thread": False},
        )
        _attach_pragmas(self.engine)
        SQLModel.metadata.create_all(self.engine)
        self._migrate()

    # -- setup ---------------------------------------------------------------

    def _migrate(self) -> None:
        """Add columns a deployed database predates; ``create_all`` never ALTERs.

        Generalises the old hardcoded ``_MEMORY_MIGRATION_COLUMNS`` dict: the
        diff is between the model and ``PRAGMA table_info``, so declaring a new
        column is the whole migration (ahd-2zr.4). The implicit-rowid names are
        skipped — ALTER-ing one on would create a real column that shadows the
        rowid the mapping relies on.
        """
        inspector = inspect(self.engine)
        tables = inspector.get_table_names()
        for spec in SOURCES.values():
            if spec.table not in tables:
                continue
            existing = {c["name"] for c in inspector.get_columns(spec.table)}
            for column in spec.model.__table__.columns:
                if column.name in existing or column.name in IMPLICIT_ROWID_NAMES:
                    continue
                sql_type = column.type.compile(self.engine.dialect)
                with self.engine.begin() as conn:
                    conn.execute(
                        text(f'ALTER TABLE "{spec.table}" ADD COLUMN "{column.name}" {sql_type}')
                    )

    def _session(self) -> Session:
        return Session(self.engine)

    @staticmethod
    def _spec(source: str) -> SourceSpec:
        try:
            return SOURCES[source]
        except KeyError as exc:
            raise KeyError(
                f"no history table for source {source!r}; add it to tables.SOURCES"
            ) from exc

    # -- writes --------------------------------------------------------------

    def insert(self, source: str, t: int, payload: dict[str, Any]) -> None:
        """Persist one sample. Keys absent from the payload become NULL columns;
        payload keys the model does not declare are ignored."""
        row = self._spec(source).row_from_payload(t, payload)
        with self._session() as session:
            session.add(row)
            session.commit()

    def prune(self, retention_days: int = 7) -> None:
        cutoff = epoch_now() - retention_days * 24 * 3600
        with self._session() as session:
            for spec in SOURCES.values():
                session.execute(delete(spec.model).where(spec.time_column < cutoff))
            session.commit()

    # -- reads ---------------------------------------------------------------

    def history(self, source: str, window: str) -> list[dict[str, Any]]:
        """Chronological points (oldest first) shaped as the OpenAPI schemas.

        The collapsed region reports nulls for a bucket holding fewer rows
        than ``HistorySpec.min_rows()``: ``AVG`` ignores NULLs and a failed
        poll inserts no row at all, so without the row count a minute with one
        lucky sample would look fully healthy (ahd-2zr.11a).
        """
        spec = self._spec(source)
        query = HistorySpec(
            source=spec,
            window=window,
            policy=self.policy,
            sample_interval_s=self.source_intervals.get(source, self.sample_interval_s),
        )
        points: list[dict[str, Any]] = []
        with self._session() as session:
            aggregate = query.aggregate_stmt()
            if aggregate is not None:
                floor = query.min_rows()
                for row in session.execute(aggregate):
                    values = row._mapping
                    sparse = values["n"] < floor
                    point: dict[str, Any] = {"t": iso_of_epoch(int(values["bucket"]))}
                    for name in spec.history:
                        point[name] = (
                            None if sparse else spec.coerce(name, values[name])
                        )
                    points.append(point)
            for row in session.execute(query.raw_stmt()):
                values = row._mapping
                point = {"t": iso_of_epoch(int(values["t"]))}
                for name in spec.history:
                    point[name] = spec.coerce(name, values[name])
                points.append(point)
        return points

    def count(self, source: str) -> int:
        """Rows stored for a source (used by tests and the deploy smoke check)."""
        spec = self._spec(source)
        with self._session() as session:
            return session.execute(
                text(f'SELECT COUNT(*) FROM "{spec.table}"')  # noqa: S608 - name from SOURCES
            ).scalar_one()
