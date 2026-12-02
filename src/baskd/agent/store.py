"""The agent service's database: conversations, proposals and run records.

The service keeps no state in memory between requests; everything a later request needs is
here. Every query is parameterised and every read that returns user data is filtered by the
owning user id. ``transition`` is a compare-and-set, so a proposal can be executed only once
even when two approvals race.

Two backends run the same SQL: PostgreSQL when the location is a ``postgresql://`` URL (the
deployed service, Cloud SQL, so state survives restarts and scale-to-zero), and SQLite for a
file path or ``:memory:`` (tests and local runs). Statements are written with ``?``
placeholders and portable syntax only (``ON CONFLICT DO NOTHING``, ``COALESCE``).
"""

from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from baskd.agent.model import Message

_SCHEMA = """
CREATE TABLE IF NOT EXISTS conversations (
    id TEXT PRIMARY KEY, user_id TEXT NOT NULL, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS messages (
    conversation_id TEXT NOT NULL, seq INTEGER NOT NULL, body TEXT NOT NULL,
    PRIMARY KEY (conversation_id, seq));
CREATE TABLE IF NOT EXISTS proposals (
    id TEXT PRIMARY KEY, user_id TEXT NOT NULL, conversation_id TEXT NOT NULL,
    status TEXT NOT NULL, summary TEXT NOT NULL, payload TEXT NOT NULL,
    payload_hash TEXT NOT NULL, changes TEXT NOT NULL, outcome TEXT,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS cancellations (
    conversation_id TEXT PRIMARY KEY, user_id TEXT NOT NULL, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS runs (
    id TEXT PRIMARY KEY, conversation_id TEXT NOT NULL, user_id TEXT NOT NULL,
    record TEXT NOT NULL, created_at TEXT NOT NULL);
"""


@dataclass
class Proposal:
    """A change set the model proposed. Nothing in it has happened until it is approved."""

    id: str
    user_id: str
    conversation_id: str
    status: str
    summary: str
    payload: dict[str, Any]
    payload_hash: str
    changes: list[dict[str, str]]
    created_at: datetime
    outcome: dict[str, Any] | None = None
    updated_at: datetime = field(default_factory=lambda: datetime.now(UTC))


class _Connection:
    """One autocommit connection to SQLite or PostgreSQL behind the same small interface.

    Callers hold ``Store._lock``; this class does no locking of its own. A PostgreSQL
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


class Store:
    def __init__(self, location: str = ":memory:") -> None:
        """``location``: a ``postgresql://`` URL, a SQLite file path, or ``:memory:``."""
        self._db = _Connection(location)
        self._lock = threading.Lock()
        with self._lock:
            for statement in _SCHEMA.split(";"):
                if statement.strip():
                    self._db.execute(statement)

    @contextmanager
    def _transaction(self) -> Iterator[_Connection]:
        """Hold the lock and run the block in one transaction; roll back if it raises."""
        with self._lock:
            self._db.execute("BEGIN")
            try:
                yield self._db
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
            self._db.execute("COMMIT")

    # Conversations -----------------------------------------------------------------------

    def create_conversation(self, user_id: str) -> str:
        cid = uuid.uuid4().hex
        self._run("INSERT INTO conversations VALUES (?, ?, ?)", cid, user_id, _now())
        return cid

    def owns_conversation(self, user_id: str, conversation_id: str) -> bool:
        row = self._one(
            "SELECT 1 FROM conversations WHERE id = ? AND user_id = ?", conversation_id, user_id
        )
        return row is not None

    def history(self, conversation_id: str) -> list[Message]:
        rows = self._all(
            "SELECT body FROM messages WHERE conversation_id = ? ORDER BY seq", conversation_id
        )
        return [json.loads(r[0]) for r in rows]

    def append(self, conversation_id: str, messages: Sequence[Message]) -> None:
        with self._transaction() as db:
            row = db.execute(
                "SELECT COALESCE(MAX(seq), -1) FROM messages WHERE conversation_id = ?",
                (conversation_id,),
            ).fetchone()
            seq = int(row[0]) + 1
            db.executemany(
                "INSERT INTO messages VALUES (?, ?, ?)",
                [(conversation_id, seq + i, json.dumps(m)) for i, m in enumerate(messages)],
            )

    def cancel(self, user_id: str, conversation_id: str) -> list[str]:
        """Stop the conversation: no more turns, and its pending proposals become ``cancelled``.

        Returns the ids of the proposals cancelled. A proposal already ``executing`` is not
        touched: its workflow call is in flight and finishes; nothing that already happened is
        undone. Safe to repeat.
        """
        now = _now()
        with self._transaction() as db:
            db.execute(
                "INSERT INTO cancellations VALUES (?, ?, ?) ON CONFLICT DO NOTHING",
                (conversation_id, user_id, now),
            )
            ids = [
                r[0]
                for r in db.execute(
                    "SELECT id FROM proposals WHERE conversation_id = ? AND user_id = ? "
                    "AND status = 'pending'",
                    (conversation_id, user_id),
                ).fetchall()
            ]
            db.execute(
                "UPDATE proposals SET status = 'cancelled', updated_at = ? "
                "WHERE conversation_id = ? AND user_id = ? AND status = 'pending'",
                (now, conversation_id, user_id),
            )
        return ids

    def is_cancelled(self, conversation_id: str) -> bool:
        row = self._one("SELECT 1 FROM cancellations WHERE conversation_id = ?", conversation_id)
        return row is not None

    # Proposals ---------------------------------------------------------------------------

    def add_proposal(self, p: Proposal) -> None:
        """Store a new pending proposal and supersede older pending ones in the conversation."""
        now = _now()
        with self._transaction() as db:
            db.execute(
                "UPDATE proposals SET status = 'superseded', updated_at = ? "
                "WHERE conversation_id = ? AND status = 'pending'",
                (now, p.conversation_id),
            )
            db.execute(
                "INSERT INTO proposals VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    p.id,
                    p.user_id,
                    p.conversation_id,
                    p.status,
                    p.summary,
                    json.dumps(p.payload),
                    p.payload_hash,
                    json.dumps(p.changes),
                    None,
                    p.created_at.isoformat(),
                    now,
                ),
            )

    def proposal(self, user_id: str, proposal_id: str) -> Proposal | None:
        """The proposal, only if ``user_id`` owns it. Another user's id looks like a missing one."""
        row = self._one(
            "SELECT id, user_id, conversation_id, status, summary, payload, payload_hash, "
            "changes, outcome, created_at, updated_at FROM proposals WHERE id = ? AND user_id = ?",
            proposal_id,
            user_id,
        )
        if row is None:
            return None
        return Proposal(
            id=row[0],
            user_id=row[1],
            conversation_id=row[2],
            status=row[3],
            summary=row[4],
            payload=json.loads(row[5]),
            payload_hash=row[6],
            changes=json.loads(row[7]),
            outcome=json.loads(row[8]) if row[8] else None,
            created_at=datetime.fromisoformat(row[9]),
            updated_at=datetime.fromisoformat(row[10]),
        )

    def transition(self, user_id: str, proposal_id: str, from_status: str, to_status: str) -> bool:
        """Compare-and-set the status. False if it was not ``from_status`` (someone else won)."""
        with self._lock:
            cursor = self._db.execute(
                "UPDATE proposals SET status = ?, updated_at = ? "
                "WHERE id = ? AND user_id = ? AND status = ?",
                (to_status, _now(), proposal_id, user_id, from_status),
            )
            return bool(cursor.rowcount == 1)

    def finish(self, user_id: str, proposal_id: str, status: str, outcome: dict[str, Any]) -> None:
        self._run(
            "UPDATE proposals SET status = ?, outcome = ?, updated_at = ? "
            "WHERE id = ? AND user_id = ? AND status = 'executing'",
            status,
            json.dumps(outcome),
            _now(),
            proposal_id,
            user_id,
        )

    def prepared_events(self, user_id: str) -> dict[str, dict[str, Any]]:
        """Event id → links, for this user's proposals that executed fully."""
        rows = self._all(
            "SELECT outcome FROM proposals WHERE user_id = ? AND status = 'executed'", user_id
        )
        out: dict[str, dict[str, Any]] = {}
        for (outcome,) in rows:
            links = json.loads(outcome).get("links", {}) if outcome else {}
            if links.get("event_id"):
                out[str(links["event_id"])] = links
        return out

    # Run records -------------------------------------------------------------------------

    def record_run(self, conversation_id: str, user_id: str, record: dict[str, Any]) -> str:
        rid = uuid.uuid4().hex
        self._run(
            "INSERT INTO runs VALUES (?, ?, ?, ?, ?)",
            rid,
            conversation_id,
            user_id,
            json.dumps(record),
            _now(),
        )
        return rid

    def runs(self, user_id: str, conversation_id: str) -> list[dict[str, Any]]:
        rows = self._all(
            "SELECT record FROM runs WHERE conversation_id = ? AND user_id = ? ORDER BY created_at",
            conversation_id,
            user_id,
        )
        return [json.loads(r[0]) for r in rows]

    def tokens_since(self, user_id: str, since: datetime) -> int:
        """Model tokens (input + output) this user's turns used since ``since`` (UTC)."""
        rows = self._all(
            "SELECT record FROM runs WHERE user_id = ? AND created_at >= ?",
            user_id,
            since.astimezone(UTC).isoformat(),
        )
        total = 0
        for (record,) in rows:
            body = json.loads(record)
            total += int(body.get("input_tokens", 0)) + int(body.get("output_tokens", 0))
        return total

    # Helpers -----------------------------------------------------------------------------

    def _run(self, sql: str, *params: Any) -> None:
        with self._lock:
            self._db.execute(sql, params)

    def _one(self, sql: str, *params: Any) -> tuple[Any, ...] | None:
        with self._lock:
            row = self._db.execute(sql, params).fetchone()
            return tuple(row) if row is not None else None

    def _all(self, sql: str, *params: Any) -> list[tuple[Any, ...]]:
        with self._lock:
            return [tuple(r) for r in self._db.execute(sql, params).fetchall()]


def _now() -> str:
    return datetime.now(UTC).isoformat()
