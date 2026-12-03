"""Accounts, sign-in identities, sessions and personal access tokens (agent service).

Three things are kept apart:

* an **account** is a person in Prepd, with a stable internal id (``acct_...``) that every
  conversation, proposal and provider connection is filed under;
* an **identity** links an account to one sign-in at an identity provider, keyed by the
  provider's issuer and stable subject. Never by email: two sign-ins with the same address
  are two accounts unless they are the same subject;
* a **session** or **access token** authenticates requests for an account. Only the SHA-256
  of its secret is stored, so a database reader cannot use one, and each can be revoked.

Every statement is parameterised. Methods that change or list credentials take the owning
account id and match on it, so one account cannot revoke or see another's. It cannot expire
rows by itself: expiry is checked when a credential is presented.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime

from baskd.sqldb import SqlStore, iso

_SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (
    id TEXT PRIMARY KEY, email TEXT NOT NULL, disabled INTEGER NOT NULL,
    created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS identities (
    issuer TEXT NOT NULL, subject TEXT NOT NULL, account_id TEXT NOT NULL,
    created_at TEXT NOT NULL, PRIMARY KEY (issuer, subject));
CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY, account_id TEXT NOT NULL, token_hash TEXT NOT NULL UNIQUE,
    label TEXT NOT NULL, created_at TEXT NOT NULL, expires_at TEXT NOT NULL,
    last_used_at TEXT NOT NULL, revoked_at TEXT);
CREATE TABLE IF NOT EXISTS access_tokens (
    id TEXT PRIMARY KEY, account_id TEXT NOT NULL, token_hash TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL, scopes TEXT NOT NULL, created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL, last_used_at TEXT, revoked_at TEXT);
CREATE TABLE IF NOT EXISTS login_flows (
    state_hash TEXT PRIMARY KEY, client_challenge TEXT NOT NULL, nonce TEXT NOT NULL,
    code_verifier TEXT NOT NULL, expires_at TEXT NOT NULL);
"""


@dataclass(frozen=True)
class Account:
    id: str
    email: str
    disabled: bool


@dataclass(frozen=True)
class Credential:
    """A stored session or access token, without its secret (which is never stored)."""

    id: str
    account_id: str
    #: The session's client label, or the token's name.
    name: str
    scopes: tuple[str, ...]
    created_at: datetime
    expires_at: datetime
    last_used_at: datetime | None
    revoked_at: datetime | None


@dataclass(frozen=True)
class LoginFlow:
    client_challenge: str
    nonce: str
    code_verifier: str
    expires_at: datetime


class AccountStore(SqlStore):
    def __init__(self, location: str = ":memory:") -> None:
        """``location``: a ``postgresql://`` URL, a SQLite file path, or ``:memory:``."""
        super().__init__(location, _SCHEMA)

    # Accounts ----------------------------------------------------------------------------

    def account_for_identity(
        self, issuer: str, subject: str, email: str, now: datetime
    ) -> tuple[Account, bool]:
        """The account behind this sign-in, created on first use. Returns (account, created)."""
        stamp = iso(now)
        with self._transaction() as db:
            row = db.execute(
                "SELECT account_id FROM identities WHERE issuer = ? AND subject = ?",
                (issuer, subject),
            ).fetchone()
            created = row is None
            if row is None:
                account_id = "acct_" + uuid.uuid4().hex
                db.execute(
                    "INSERT INTO accounts VALUES (?, ?, ?, ?)", (account_id, email, 0, stamp)
                )
                db.execute(
                    "INSERT INTO identities VALUES (?, ?, ?, ?) ON CONFLICT DO NOTHING",
                    (issuer, subject, account_id, stamp),
                )
                row = db.execute(
                    "SELECT account_id FROM identities WHERE issuer = ? AND subject = ?",
                    (issuer, subject),
                ).fetchone()
                if row[0] != account_id:  # another instance signed the same person in first
                    db.execute("DELETE FROM accounts WHERE id = ?", (account_id,))
                    created = False
            else:
                # The address is only a label; keep it current. It never selects an account.
                db.execute("UPDATE accounts SET email = ? WHERE id = ?", (email, row[0]))
            found = db.execute(
                "SELECT id, email, disabled FROM accounts WHERE id = ?", (row[0],)
            ).fetchone()
        return Account(found[0], found[1], bool(found[2])), created

    def account(self, account_id: str) -> Account | None:
        row = self._one("SELECT id, email, disabled FROM accounts WHERE id = ?", account_id)
        return Account(row[0], row[1], bool(row[2])) if row else None

    def set_disabled(self, account_id: str, disabled: bool) -> None:
        """Operator switch: a disabled account's sessions and tokens stop working at once."""
        self._run("UPDATE accounts SET disabled = ? WHERE id = ?", int(disabled), account_id)

    # Sessions ----------------------------------------------------------------------------

    def create_session(
        self, account_id: str, token_hash: str, label: str, expires_at: datetime, now: datetime
    ) -> str:
        session_id = "sess_" + uuid.uuid4().hex
        self._run(
            "INSERT INTO sessions VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            session_id,
            account_id,
            token_hash,
            label,
            iso(now),
            iso(expires_at),
            iso(now),
            None,
        )
        return session_id

    def session_by_hash(self, token_hash: str) -> Credential | None:
        row = self._one(
            "SELECT id, account_id, label, created_at, expires_at, last_used_at, revoked_at "
            "FROM sessions WHERE token_hash = ?",
            token_hash,
        )
        return _session(row) if row else None

    def sessions(self, account_id: str) -> list[Credential]:
        rows = self._all(
            "SELECT id, account_id, label, created_at, expires_at, last_used_at, revoked_at "
            "FROM sessions WHERE account_id = ? AND revoked_at IS NULL ORDER BY created_at",
            account_id,
        )
        return [_session(row) for row in rows]

    def touch_session(self, session_id: str, now: datetime) -> None:
        self._run("UPDATE sessions SET last_used_at = ? WHERE id = ?", iso(now), session_id)

    def revoke_session(self, account_id: str, session_id: str, now: datetime) -> bool:
        """Revoke one of ``account_id``'s sessions. False if it is not theirs or already gone."""
        changed = self._run(
            "UPDATE sessions SET revoked_at = ? "
            "WHERE id = ? AND account_id = ? AND revoked_at IS NULL",
            iso(now),
            session_id,
            account_id,
        )
        return changed == 1

    def revoke_all_sessions(self, account_id: str, now: datetime) -> int:
        return self._run(
            "UPDATE sessions SET revoked_at = ? WHERE account_id = ? AND revoked_at IS NULL",
            iso(now),
            account_id,
        )

    # Personal access tokens --------------------------------------------------------------

    def create_token(
        self,
        account_id: str,
        token_hash: str,
        name: str,
        scopes: tuple[str, ...],
        expires_at: datetime,
        now: datetime,
    ) -> str:
        token_id = "pat_" + uuid.uuid4().hex
        self._run(
            "INSERT INTO access_tokens VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            token_id,
            account_id,
            token_hash,
            name,
            " ".join(scopes),
            iso(now),
            iso(expires_at),
            None,
            None,
        )
        return token_id

    def token_by_hash(self, token_hash: str) -> Credential | None:
        row = self._one(
            "SELECT id, account_id, name, scopes, created_at, expires_at, last_used_at, "
            "revoked_at FROM access_tokens WHERE token_hash = ?",
            token_hash,
        )
        return _token(row) if row else None

    def tokens(self, account_id: str) -> list[Credential]:
        """This account's tokens, revoked ones included so the user can see what happened."""
        rows = self._all(
            "SELECT id, account_id, name, scopes, created_at, expires_at, last_used_at, "
            "revoked_at FROM access_tokens WHERE account_id = ? ORDER BY created_at",
            account_id,
        )
        return [_token(row) for row in rows]

    def touch_token(self, token_id: str, now: datetime) -> None:
        self._run("UPDATE access_tokens SET last_used_at = ? WHERE id = ?", iso(now), token_id)

    def revoke_token(self, account_id: str, token_id: str, now: datetime) -> bool:
        changed = self._run(
            "UPDATE access_tokens SET revoked_at = ? "
            "WHERE id = ? AND account_id = ? AND revoked_at IS NULL",
            iso(now),
            token_id,
            account_id,
        )
        return changed == 1

    # Sign-in flows -----------------------------------------------------------------------

    def add_login_flow(self, state_hash: str, flow: LoginFlow, now: datetime) -> None:
        """Remember a started sign-in; expired ones are swept at the same time."""
        with self._transaction() as db:
            db.execute("DELETE FROM login_flows WHERE expires_at < ?", (iso(now),))
            db.execute(
                "INSERT INTO login_flows VALUES (?, ?, ?, ?, ?)",
                (
                    state_hash,
                    flow.client_challenge,
                    flow.nonce,
                    flow.code_verifier,
                    iso(flow.expires_at),
                ),
            )

    def take_login_flow(self, state_hash: str) -> LoginFlow | None:
        """Return the flow and delete it: a ``state`` works once, whatever happens next."""
        with self._transaction() as db:
            row = db.execute(
                "SELECT client_challenge, nonce, code_verifier, expires_at FROM login_flows "
                "WHERE state_hash = ?",
                (state_hash,),
            ).fetchone()
            db.execute("DELETE FROM login_flows WHERE state_hash = ?", (state_hash,))
        if row is None:
            return None
        return LoginFlow(row[0], row[1], row[2], datetime.fromisoformat(row[3]))


def _when(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


def _session(row: tuple[object, ...]) -> Credential:
    return Credential(
        id=str(row[0]),
        account_id=str(row[1]),
        name=str(row[2]),
        scopes=(),
        created_at=datetime.fromisoformat(str(row[3])),
        expires_at=datetime.fromisoformat(str(row[4])),
        last_used_at=_when(str(row[5]) if row[5] else None),
        revoked_at=_when(str(row[6]) if row[6] else None),
    )


def _token(row: tuple[object, ...]) -> Credential:
    return Credential(
        id=str(row[0]),
        account_id=str(row[1]),
        name=str(row[2]),
        scopes=tuple(str(row[3]).split()),
        created_at=datetime.fromisoformat(str(row[4])),
        expires_at=datetime.fromisoformat(str(row[5])),
        last_used_at=_when(str(row[6]) if row[6] else None),
        revoked_at=_when(str(row[7]) if row[7] else None),
    )
