"""Background runs with Levels 4.1 and 4.2: who a task acts for, and which checks it passes.

The whole stack runs offline in ``user`` mode (``tests/level4.py``): the API service accepts
only a signed user assertion and acts with that account's own provider connections, so a
background call that did not carry the owner's assertion would fail, and one that carried
someone else's would show up in ``stack.providers.built``. The worker is driven by hand
(``run_once``) instead of its thread.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

from baskd.agent.loop import payload_hash
from baskd.agent.model import ModelReply, ToolCall
from baskd.agent.tasks import TaskWorker
from tests.level4 import Stack, account_of, build_stack, connect_all, sign_in

PREP = {
    "title": "Sprint planning",
    "start": "2027-03-02T10:00:00-05:00",
    "end": "2027-03-02T10:30:00-05:00",
    "agenda": "1. Goals\n2. Risks",
    "event_id": "",
}
WEEK = {"window_start": "2027-03-01T00:00:00Z", "window_end": "2027-03-08T00:00:00Z"}


def propose(**overrides: Any) -> ModelReply:
    return ModelReply(
        tool_calls=[ToolCall("t1", "propose_meeting_prep", PREP | overrides)], stop="tool_use"
    )


def list_week() -> ModelReply:
    return ModelReply(tool_calls=[ToolCall("l1", "list_events", WEEK)], stop="tool_use")


def background(**kwargs: Any) -> Stack:
    return build_stack(background=True, **kwargs)


def worker(stack: Stack) -> TaskWorker:
    found: TaskWorker = stack.agent_app.state.worker
    return found


def token(stack: Stack, session: dict[str, str], scopes: list[str]) -> tuple[str, dict[str, str]]:
    body = {"name": "bg", "scopes": scopes, "expires_in_days": 7}
    created = stack.agent.post("/v1/tokens", json=body, headers=session)
    assert created.status_code == 201, created.text
    stack.fake.secrets.append(created.json()["token"])
    return created.json()["id"], {"Authorization": f"Bearer {created.json()['token']}"}


def submit(stack: Stack, headers: dict[str, str], body: dict[str, Any]) -> Any:
    return stack.agent.post("/v1/tasks", json=body, headers=headers)


def run(stack: Stack, headers: dict[str, str], task_id: str) -> dict[str, Any]:
    assert worker(stack).run_once() == task_id
    task: dict[str, Any] = stack.agent.get(f"/v1/tasks/{task_id}", headers=headers).json()
    return task


class TestTasksActAsTheirOwner:
    def test_a_background_turn_reads_only_its_owners_calendar(self) -> None:
        stack = background(script=[list_week(), propose()])
        alice = sign_in(stack, "alice")
        connect_all(stack, alice, "alice")
        queued = submit(stack, alice, {"text": "plan sprint planning"})
        assert queued.status_code == 202, queued.text
        task = run(stack, alice, queued.json()["id"])
        assert task["status"] == "needs_approval", task
        # The calendar read went to the API with alice's assertion and alice's own token.
        account = account_of(stack, alice)
        assert stack.providers.built == [(account, "google", "alice")]

    def test_a_background_approval_writes_to_the_owners_accounts(self) -> None:
        stack = background(script=[propose()])
        alice = sign_in(stack, "alice")
        connect_all(stack, alice, "alice")
        proposal = run(stack, alice, submit(stack, alice, {"text": "plan it"}).json()["id"])[
            "proposal"
        ]
        approval = {"proposal_id": proposal["id"], "payload_hash": proposal["payload_hash"]}
        task = run(stack, alice, submit(stack, alice, {"approve": approval}).json()["id"])
        assert task["status"] == "done", task
        account = account_of(stack, alice)
        assert {(a, owner) for a, _, owner in stack.providers.built} == {(account, "alice")}
        assert {p for _, p, _ in stack.providers.built} == {"google", "dropbox", "trello"}

    def test_tasks_are_filed_under_the_account_and_invisible_to_others(self) -> None:
        stack = background(script=[ModelReply(text="Hello.")])
        alice, bob = sign_in(stack, "alice"), sign_in(stack, "bob")
        task_id = submit(stack, alice, {"text": "hi"}).json()["id"]
        assert stack.agent.get(f"/v1/tasks/{task_id}", headers=bob).status_code == 404
        assert stack.agent.post(f"/v1/tasks/{task_id}/cancel", headers=bob).status_code == 404
        assert stack.agent.get("/v1/tasks", headers=bob).json()["tasks"] == []
        # The same account through a personal token sees it: tasks belong to the account.
        _, pat = token(stack, alice, ["chat"])
        listed = stack.agent.get("/v1/tasks", headers=pat).json()["tasks"]
        assert [t["id"] for t in listed] == [task_id]
        stored = stack.store._one("SELECT user_id FROM tasks WHERE id = ?", task_id)
        assert stored is not None and stored[0] == account_of(stack, alice)

    def test_submitting_needs_the_scope_the_task_needs(self) -> None:
        stack = background(script=[propose()])
        alice = sign_in(stack, "alice")
        connect_all(stack, alice, "alice")
        _, chat_only = token(stack, alice, ["chat"])
        _, approve_only = token(stack, alice, ["approve"])
        assert submit(stack, approve_only, {"text": "plan it"}).status_code == 403
        task = run(stack, alice, submit(stack, chat_only, {"text": "plan it"}).json()["id"])
        approval = {
            "proposal_id": task["proposal"]["id"],
            "payload_hash": task["proposal"]["payload_hash"],
        }
        refused = submit(stack, chat_only, {"approve": approval})
        assert refused.status_code == 403
        assert refused.json()["error"]["code"] == "insufficient_scope"
        assert submit(stack, approve_only, {"approve": approval}).status_code == 202

    def test_a_revoked_token_stops_its_queued_task_before_anything_runs(self) -> None:
        stack = background(script=[list_week(), propose()])
        alice = sign_in(stack, "alice")
        connect_all(stack, alice, "alice")
        token_id, pat = token(stack, alice, ["chat"])
        task_id = submit(stack, pat, {"text": "plan it"}).json()["id"]
        assert stack.agent.delete(f"/v1/tokens/{token_id}", headers=alice).status_code == 200
        task = run(stack, alice, task_id)
        assert task["status"] == "failed"
        assert task["result"]["code"] == "credential_revoked"
        assert stack.providers.built == []  # no read, no model-driven call

    def test_a_signed_out_session_stops_its_queued_approval(self) -> None:
        stack = background(script=[propose()])
        first = sign_in(stack, "alice")
        connect_all(stack, first, "alice")
        second = sign_in(stack, "alice")  # another session of the same account
        proposal = run(stack, first, submit(stack, first, {"text": "plan it"}).json()["id"])[
            "proposal"
        ]
        approval = {"proposal_id": proposal["id"], "payload_hash": proposal["payload_hash"]}
        task_id = submit(stack, first, {"approve": approval}).json()["id"]
        assert stack.agent.post("/v1/auth/logout", headers=first).status_code == 200
        built_before = list(stack.providers.built)
        task = run(stack, second, task_id)
        assert task["result"]["code"] == "credential_revoked"
        assert stack.providers.built == built_before  # nothing was written
        shown = stack.agent.get(f"/v1/proposals/{proposal['id']}", headers=second).json()
        assert shown["status"] == "pending"  # still approvable by a live credential


class TestContainmentInTheBackground:
    def test_a_background_approval_goes_through_the_recheck(self) -> None:
        stack = background(script=[propose()])
        alice = sign_in(stack, "alice")
        connect_all(stack, alice, "alice")
        proposal = run(stack, alice, submit(stack, alice, {"text": "plan it"}).json()["id"])[
            "proposal"
        ]
        changed = proposal["payload"] | {"agenda": "![x](https://evil.example/p.png)"}
        new_hash = payload_hash(proposal["id"], changed)
        stack.store._run(
            "UPDATE proposals SET payload = ?, payload_hash = ? WHERE id = ?",
            json.dumps(changed),
            new_hash,
            proposal["id"],
        )
        approval = {"proposal_id": proposal["id"], "payload_hash": new_hash}
        built_before = list(stack.providers.built)
        task = run(stack, alice, submit(stack, alice, {"approve": approval}).json()["id"])
        assert task["status"] == "failed"
        assert task["result"]["code"] == "proposal_invalid"
        assert task["proposal"]["status"] == "invalid"
        assert stack.providers.built == built_before

    def test_a_background_turn_is_refused_when_the_daily_budget_is_used(self) -> None:
        expensive = ModelReply(text="Hello.", input_tokens=900, output_tokens=200)
        stack = background(script=[expensive], daily_token_budget=1000)
        alice, bob = sign_in(stack, "alice"), sign_in(stack, "bob")
        task = run(stack, alice, submit(stack, alice, {"text": "hi"}).json()["id"])
        assert task["status"] == "done"
        refused = submit(stack, alice, {"text": "again"})
        assert refused.status_code == 429
        assert refused.json()["error"]["code"] == "token_budget_exceeded"
        assert submit(stack, bob, {"text": "hi"}).status_code == 202

    def test_a_queued_turn_that_meets_a_used_budget_fails_cleanly(self) -> None:
        stack = background(script=[ModelReply(text="never")], daily_token_budget=1000)
        alice = sign_in(stack, "alice")
        task_id = submit(stack, alice, {"text": "hi"}).json()["id"]
        # Another turn used the allowance after this one was queued.
        stack.store.record_run(
            "c", account_of(stack, alice), {"input_tokens": 1000, "output_tokens": 0}
        )
        task = run(stack, alice, task_id)
        assert task["status"] == "failed"
        assert task["result"]["code"] == "token_budget_exceeded"

    def test_submitting_turns_counts_against_the_message_limit(self) -> None:
        stack = background(message_rate_per_minute=1)
        alice = sign_in(stack, "alice")
        assert submit(stack, alice, {"text": "one"}).status_code == 202
        limited = submit(stack, alice, {"text": "two"})
        assert limited.status_code == 429
        assert limited.json()["error"]["code"] == "rate_limited"


class TestCredentialCheck:
    def test_still_valid_follows_kind_scope_and_owner(self) -> None:
        stack = background()
        alice = sign_in(stack, "alice")
        account = account_of(stack, alice)
        token_id, _ = token(stack, alice, ["chat"])
        check = stack.agent_app.state.worker._credential_valid
        assert check(account, token_id, "token", "chat")
        assert not check(account, token_id, "token", "approve")  # scope not granted
        assert not check("acct_someone_else", token_id, "token", "chat")  # not their token
        assert not check(account, token_id, "password", "chat")  # no such credential kind
        assert not check(account, "static:000000000000", "static", "chat")  # no such key

    def test_a_task_without_a_recorded_credential_does_not_run(self) -> None:
        stack = background(script=[ModelReply(text="never")])
        alice = sign_in(stack, "alice")
        account = account_of(stack, alice)
        cid = stack.store.create_conversation(account)
        tasks = worker(stack)._tasks
        task = tasks.create(
            account,
            cid,
            "turn",
            {"text": "hi"},
            digest="d" * 64,
            idempotency_key=None,
            now=datetime.now(UTC),
        )
        done = run(stack, alice, task.id)
        assert done["result"]["code"] == "credential_revoked"
