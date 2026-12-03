"""Where the API service keeps each user's provider connections and pending connect flows.

Every statement is parameterised and every read or write names the owning ``account_id``:
there is no method that returns a connection without one. Tokens arrive here already
encrypted (:mod:`.vault`); this module never sees a plaintext token or the key.

``version`` makes a token replacement a compare-and-set: when two refreshes race, the second
one sees that the row moved on and uses the stored result instead of overwriting it.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from baskd.sqldb import SqlStore, iso

_SCHEMA = """
CREATE TABLE IF NOT EXISTS provider_connections (
    account_id TEXT NOT NULL, provider TEXT NOT NULL, status TEXT NOT NULL,
    external_id TEXT NOT NULL, external_label TEXT NOT NULL, scopes TEXT NOT NULL,
    access_token TEXT NOT NULL, refresh_token TEXT, expires_at TEXT,
    settings TEXT NOT NULL, detail TEXT NOT NULL, version INTEGER NOT NULL,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
    PRIMARY KEY (account_id, provider));
CREATE TABLE IF NOT EXISTS connection_flows (
    state_hash TEXT PRIMARY KEY, account_id TEXT NOT NULL, credential_id TEXT NOT NULL,
    provider TEXT NOT NULL, code_verifier TEXT NOT NULL, expires_at TEXT NOT NULL);
"""

_COLUMNS = (
    "account_id, provider, status, external_id, external_label, scopes, access_token, "
    "refresh_token, expires_at, settings, detail, version, created_at, updated_at"
)


@dataclass
class StoredConnection:
    """One user's link to one provider. Token fields hold ciphertext."""

    account_id: str
    provider: str
    #: ``connected`` or ``needs_attention``.
    status: str
    #: The provider's own id of the external account (Google ``sub``, Dropbox account id...).
    external_id: str
    #: What the user recognises it by (an email address or username).
    external_label: str
    scopes: str
    access_token: str
    refresh_token: str | None
    expires_at: datetime | None
    #: Non-secret choices, e.g. the Trello list issues are created in.
    settings: dict[str, Any] = field(default_factory=dict)
    #: Why it needs attention, in words the user can act on. Empty when connected.
    detail: str = ""
    version: int = 0
    created_at: datetime | None = None
    updated_at: datetime | None = None


@dataclass(frozen=True)
class StoredFlow:
    account_id: str
    credential_id: str
    provider: str
    code_verifier: str
    expires_at: datetime


class ConnectionStore(SqlStore):
    def __init__(self, location: str = ":memory:") -> None:
        """``location``: a ``postgresql://`` URL, a SQLite file path, or ``:memory:``."""
        super().__init__(location, _SCHEMA)

    # Connections -------------------------------------------------------------------------

    def get(self, account_id: str, provider: str) -> StoredConnection | None:
        row = self._one(
            f"SELECT {_COLUMNS} FROM provider_connections WHERE account_id = ? AND provider = ?",
            account_id,
            provider,
        )
        return _connection(row) if row else None

    def list(self, account_id: str) -> list[StoredConnection]:
        rows = self._all(
            f"SELECT {_COLUMNS} FROM provider_connections WHERE account_id = ? ORDER BY provider",
            account_id,
        )
        return [_connection(row) for row in rows]

    def put(self, connection: StoredConnection, now: datetime) -> None:
        """Insert, or replace this account's connection to the provider (a reconnect)."""
        stamp = iso(now)
        with self._transaction() as db:
            db.execute(
                "DELETE FROM provider_connections WHERE account_id = ? AND provider = ?",
                (connection.account_id, connection.provider),
            )
            db.execute(
                f"INSERT INTO provider_connections ({_COLUMNS}) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    connection.account_id,
                    connection.provider,
                    connection.status,
                    connection.external_id,
                    connection.external_label,
                    connection.scopes,
                    connection.access_token,
                    connection.refresh_token,
                    iso(connection.expires_at) if connection.expires_at else None,
                    json.dumps(connection.settings),
                    connection.detail,
                    1,
                    stamp,
                    stamp,
                ),
            )

    def replace_tokens(
        self,
        account_id: str,
        provider: str,
        version: int,
        *,
        access_token: str,
        refresh_token: str | None,
        expires_at: datetime | None,
        now: datetime,
    ) -> bool:
        """Save refreshed tokens if the row is still at ``version``. False: someone else did."""
        changed = self._run(
            "UPDATE provider_connections SET access_token = ?, refresh_token = ?, "
            "expires_at = ?, status = 'connected', detail = '', version = version + 1, "
            "updated_at = ? WHERE account_id = ? AND provider = ? AND version = ?",
            access_token,
            refresh_token,
            iso(expires_at) if expires_at else None,
            iso(now),
            account_id,
            provider,
            version,
        )
        return changed == 1

    def mark(self, account_id: str, provider: str, status: str, detail: str, now: datetime) -> None:
        self._run(
            "UPDATE provider_connections SET status = ?, detail = ?, version = version + 1, "
            "updated_at = ? WHERE account_id = ? AND provider = ?",
            status,
            detail,
            iso(now),
            account_id,
            provider,
        )

    def update_settings(
        self, account_id: str, provider: str, settings: dict[str, Any], now: datetime
    ) -> None:
        self._run(
            "UPDATE provider_connections SET settings = ?, version = version + 1, "
            "updated_at = ? WHERE account_id = ? AND provider = ?",
            json.dumps(settings),
            iso(now),
            account_id,
            provider,
        )

    def delete(self, account_id: str, provider: str) -> bool:
        """Remove the stored credentials. True if there was a connection."""
        changed = self._run(
            "DELETE FROM provider_connections WHERE account_id = ? AND provider = ?",
            account_id,
            provider,
        )
        return changed == 1

    # Connect flows -----------------------------------------------------------------------

    def add_flow(self, state_hash: str, flow: StoredFlow, now: datetime) -> None:
        """Remember a started flow; expired ones are swept at the same time."""
        with self._transaction() as db:
            db.execute("DELETE FROM connection_flows WHERE expires_at < ?", (iso(now),))
            db.execute(
                "INSERT INTO connection_flows VALUES (?, ?, ?, ?, ?, ?)",
                (
                    state_hash,
                    flow.account_id,
                    flow.credential_id,
                    flow.provider,
                    flow.code_verifier,
                    iso(flow.expires_at),
                ),
            )

    def take_flow(self, state_hash: str) -> StoredFlow | None:
        """Return the flow and delete it, so a ``state`` works once whatever happens next."""
        with self._transaction() as db:
            row = db.execute(
                "SELECT account_id, credential_id, provider, code_verifier, expires_at "
                "FROM connection_flows WHERE state_hash = ?",
                (state_hash,),
            ).fetchone()
            db.execute("DELETE FROM connection_flows WHERE state_hash = ?", (state_hash,))
        if row is None:
            return None
        return StoredFlow(row[0], row[1], row[2], row[3], datetime.fromisoformat(row[4]))


def _connection(row: tuple[Any, ...]) -> StoredConnection:
    return StoredConnection(
        account_id=row[0],
        provider=row[1],
        status=row[2],
        external_id=row[3],
        external_label=row[4],
        scopes=row[5],
        access_token=row[6],
        refresh_token=row[7],
        expires_at=datetime.fromisoformat(row[8]) if row[8] else None,
        settings=json.loads(row[9]),
        detail=row[10],
        version=int(row[11]),
        created_at=datetime.fromisoformat(row[12]),
        updated_at=datetime.fromisoformat(row[13]),
    )
