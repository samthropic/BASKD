"""One small SQL connection wrapper shared by the stores of both services.

Two backends run the same SQL: PostgreSQL when the location is a ``postgresql://`` URL
(deployed, Cloud SQL) and SQLite for a file path or ``:memory:`` (tests and local runs).
Statements are written with ``?`` placeholders and portable syntax only. It cannot pool
connections or retry a statement: each store holds one connection behind its own lock.
"""

from __future__ import annotations

import sqlite3
import threading
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any


class Connection:
    """One autocommit connection to SQLite or PostgreSQL behind the same small interface.

    Callers hold the owning store's lock; this class does no locking of its own. A PostgreSQL
    connection that broke (Cloud SQL restarts, idle timeouts) is reopened before the next
    statement; a statement that fails mid-flight is not retried.
    """

    def __init__(self, location: str) -> None:
        self._location = location
        self.postgres = location.startswith(("postgresql://", "postgres://"))
        self._conn: Any = None
        self._open()

    def _open(self) -> None:
        if self.postgres:
            import psycopg  # only the deployed service needs the driver

            self._conn = psycopg.connect(self._location, autocommit=True)
        else:
            self._conn = sqlite3.connect(
                self._location, check_same_thread=False, isolation_level=None
            )

    def _sql(self, sql: str) -> str:
        return sql.replace("?", "%s") if self.postgres else sql

    def _ready(self) -> Any:
        if self.postgres and (self._conn.closed or self._conn.broken):
            self._open()
        return self._conn

    def execute(self, sql: str, params: Sequence[Any] = ()) -> Any:
        return self._ready().execute(self._sql(sql), tuple(params))

    def executemany(self, sql: str, rows: Sequence[Sequence[Any]]) -> None:
        conn = self._ready()
        if self.postgres:
            with conn.cursor() as cur:
                cur.executemany(self._sql(sql), rows)
        else:
            conn.executemany(sql, rows)


class SqlStore:
    """Base for a store: creates its tables, then runs parameterised statements under a lock.

    Subclasses pass their ``CREATE TABLE IF NOT EXISTS`` statements. It does not migrate an
    existing table to a new shape.
    """

    def __init__(self, location: str, schema: str) -> None:
        self._db = Connection(location)
        self._lock = threading.Lock()
        with self._lock:
            for statement in schema.split(";"):
                if statement.strip():
                    self._db.execute(statement)

    @contextmanager
    def _transaction(self) -> Iterator[Connection]:
        """Hold the lock and run the block in one transaction; roll back if it raises."""
        with self._lock:
            self._db.execute("BEGIN")
            try:
                yield self._db
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
            self._db.execute("COMMIT")

    def _run(self, sql: str, *params: Any) -> int:
        """Execute one statement and return how many rows it changed."""
        with self._lock:
            return int(self._db.execute(sql, params).rowcount)

    def _one(self, sql: str, *params: Any) -> tuple[Any, ...] | None:
        with self._lock:
            row = self._db.execute(sql, params).fetchone()
            return tuple(row) if row is not None else None

    def _all(self, sql: str, *params: Any) -> list[tuple[Any, ...]]:
        with self._lock:
            return [tuple(r) for r in self._db.execute(sql, params).fetchall()]


def iso(moment: datetime) -> str:
    """How every store writes a time: ISO 8601 in UTC, so strings sort like the times."""
    return moment.astimezone(UTC).isoformat()
