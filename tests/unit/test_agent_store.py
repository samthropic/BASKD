"""The agent store's contract, run against SQLite and, when configured, PostgreSQL.

The PostgreSQL cases need ``BASKD_AGENT_TEST_DATABASE_URL`` (CI starts a ``postgres`` service
for them; locally: ``docker run -p 55432:5432 -e POSTGRES_PASSWORD=test postgres:16-alpine``
and ``postgresql://postgres:test@localhost:55432/postgres``). Without it they skip. Every test
uses fresh user ids, so runs against a shared database do not see each other's rows.
"""

from __future__ import annotations

import os
import uuid
from datetime import UTC, datetime
from pathlib import Path

import pytest

from baskd.agent.store import Proposal, Store

PG_URL = os.environ.get("BASKD_AGENT_TEST_DATABASE_URL")


@pytest.fixture(params=["sqlite", "postgres"])
def location(request: pytest.FixtureRequest, tmp_path: Path) -> str:
    if request.param == "sqlite":
        return str(tmp_path / "prepd.sqlite3")
    if not PG_URL:
        pytest.skip("BASKD_AGENT_TEST_DATABASE_URL is not set")
    return PG_URL


def user() -> str:
    return "u-" + uuid.uuid4().hex[:12]


def proposal(user_id: str, cid: str, **overrides: object) -> Proposal:
    fields: dict[str, object] = {
        "id": uuid.uuid4().hex,
        "user_id": user_id,
        "conversation_id": cid,
        "status": "pending",
        "summary": "Prep sprint planning",
        "payload": {"title": "Sprint planning"},
        "payload_hash": "a" * 64,
        "changes": [{"kind": "create_event", "detail": "Sprint planning"}],
        "created_at": datetime.now(UTC),
    }
    fields.update(overrides)
    return Proposal(**fields)  # type: ignore[arg-type]


def test_conversation_history_keeps_order_across_appends(location: str) -> None:
    store, u = Store(location), user()
    cid = store.create_conversation(u)
    store.append(cid, [{"role": "user", "content": "one"}])
    store.append(cid, [{"role": "assistant", "content": "two"}, {"role": "user", "content": "3"}])
    assert [m["content"] for m in store.history(cid)] == ["one", "two", "3"]
    assert store.owns_conversation(u, cid)
    assert not store.owns_conversation(user(), cid)


def test_proposal_lifecycle_runs_once_and_is_private(location: str) -> None:
    store, u = Store(location), user()
    cid = store.create_conversation(u)
    p = proposal(u, cid)
    store.add_proposal(p)
    assert store.proposal(user(), p.id) is None
    assert store.transition(u, p.id, "pending", "executing")
    assert not store.transition(u, p.id, "pending", "executing")
    store.finish(u, p.id, "executed", {"links": {"event_id": "ev1", "agenda": "x"}})
    got = store.proposal(u, p.id)
    assert got is not None and got.status == "executed"
    assert got.payload == p.payload and got.changes == p.changes
    assert store.prepared_events(u) == {"ev1": {"event_id": "ev1", "agenda": "x"}}


def test_new_proposal_supersedes_pending_one(location: str) -> None:
    store, u = Store(location), user()
    cid = store.create_conversation(u)
    first, second = proposal(u, cid), proposal(u, cid)
    store.add_proposal(first)
    store.add_proposal(second)
    assert store.proposal(u, first.id).status == "superseded"  # type: ignore[union-attr]
    assert store.proposal(u, second.id).status == "pending"  # type: ignore[union-attr]


def test_failed_transaction_changes_nothing(location: str) -> None:
    store, u = Store(location), user()
    cid = store.create_conversation(u)
    first = proposal(u, cid)
    store.add_proposal(first)
    with pytest.raises(Exception):  # noqa: B017 - sqlite3 and psycopg raise different types
        store.add_proposal(proposal(u, cid, id=first.id))  # duplicate key after the UPDATE
    assert store.proposal(u, first.id).status == "pending"  # type: ignore[union-attr]
    store.add_proposal(proposal(u, cid))  # the connection is usable afterwards


def test_cancel_is_idempotent_and_only_touches_pending(location: str) -> None:
    store, u = Store(location), user()
    cid = store.create_conversation(u)
    pending = proposal(u, cid)
    store.add_proposal(pending)
    assert store.cancel(u, cid) == [pending.id]
    assert store.cancel(u, cid) == []
    assert store.is_cancelled(cid)
    assert store.proposal(u, pending.id).status == "cancelled"  # type: ignore[union-attr]


def test_runs_are_per_user(location: str) -> None:
    store, u = Store(location), user()
    cid = store.create_conversation(u)
    store.record_run(cid, u, {"stop_reason": "end_turn"})
    assert store.runs(u, cid) == [{"stop_reason": "end_turn"}]
    assert store.runs(user(), cid) == []


def test_state_survives_a_new_store(location: str) -> None:
    u = user()
    first = Store(location)
    cid = first.create_conversation(u)
    p = proposal(u, cid)
    first.add_proposal(p)
    again = Store(location)
    assert again.owns_conversation(u, cid)
    assert again.proposal(u, p.id).status == "pending"  # type: ignore[union-attr]


def test_postgres_reconnects_after_the_connection_drops() -> None:
    if not PG_URL:
        pytest.skip("BASKD_AGENT_TEST_DATABASE_URL is not set")
    store, u = Store(PG_URL), user()
    store._db._conn.close()  # what a Cloud SQL restart looks like to the client
    assert store.owns_conversation(u, store.create_conversation(u))
