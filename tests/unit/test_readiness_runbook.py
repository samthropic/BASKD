"""The agent runbook's manual procedures (docs/READINESS.md §4.4), run against a real store.

A process killed between the approval's compare-and-set and ``finish`` leaves a proposal in
``executing`` forever: approve and reject both refuse it. The runbook marks it failed and
uncertain with one SQL statement; this test runs that exact statement.
"""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path

import pytest

from baskd.agent.approvals import ApprovalError, approve, reject
from baskd.agent.loop import Agent
from baskd.agent.model import ScriptedModel
from baskd.agent.store import Store
from tests.unit.test_agent_service import api_for, propose

#: Copied verbatim into docs/READINESS.md §4.4. Keep them identical.
FIND_STUCK = (
    "SELECT id, user_id, conversation_id, updated_at FROM proposals "
    "WHERE status = 'executing' AND updated_at < ?"
)
MARK_UNCERTAIN = (
    "UPDATE proposals SET status = 'failed', outcome = ?, updated_at = ? "
    "WHERE id = ? AND status = 'executing'"
)
OUTCOME = {
    "ok": False,
    "uncertain": True,
    "steps": [],
    "links": {},
    "error": {
        "code": "agent_restarted",
        "message": "The service restarted while this ran; check the calendar before retrying.",
        "failed_step": None,
        "retryable": True,
    },
}


def test_stuck_executing_proposal_is_released_by_the_runbook_sql(tmp_path: Path) -> None:
    store = Store(str(tmp_path / "prepd.sqlite3"))
    cid = store.create_conversation("alice")
    agent = Agent(ScriptedModel([propose()]), api_for(), store)
    proposal = agent.handle("alice", cid, "x").proposal
    assert proposal is not None
    # The process died after the compare-and-set: nothing finished the run.
    assert store.transition("alice", proposal.id, "pending", "executing")

    for action in (
        lambda: approve(store, api_for(), "alice", proposal.id, proposal.payload_hash, ttl()),
        lambda: reject(store, "alice", proposal.id),
    ):
        with pytest.raises(ApprovalError) as refused:
            action()
        assert refused.value.code == "proposal_not_pending"

    stuck = store._all(FIND_STUCK, "9999-12-31T00:00:00+00:00")
    assert [row[0] for row in stuck] == [proposal.id]
    store._run(MARK_UNCERTAIN, json.dumps(OUTCOME), "2026-12-03T00:00:00+00:00", proposal.id)

    after = store.proposal("alice", proposal.id)
    assert after is not None and after.status == "failed"
    assert after.outcome is not None and after.outcome["uncertain"] is True
    assert store._all(FIND_STUCK, "9999-12-31T00:00:00+00:00") == []


def ttl() -> timedelta:
    return timedelta(minutes=30)
