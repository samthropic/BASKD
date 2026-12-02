"""Background runs: hand off, leave, come back; restarts, cancellation, isolation and limits.

The model is scripted and the API service runs in memory. A "crash" is a ``BaseException``
raised inside the worker: it escapes ``run_once`` exactly like a killed process would leave
the database, with the task ``running`` and its lease held. A "restart" is a new
:class:`Store` on the same SQLite file and a new worker with another owner id and a clock
moved past the lease.
"""

from __future__ import annotations

import os
import time
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from baskd.agent.api_client import BaskdApi, HttpBaskdApi
from baskd.agent.app import AgentSettings, create_agent_app
from baskd.agent.loop import Agent, Limits
from baskd.agent.model import Message, Model, ModelReply, ModelUnavailable, ScriptedModel, ToolCall
from baskd.agent.store import Store
from baskd.agent.tasks import TaskError, TaskStore, TaskWorker
from tests.unit.test_agent_service import ALICE, BOB, A, B, api_for, propose

WINDOW = (datetime(2027, 3, 1, tzinfo=UTC), datetime(2027, 3, 3, tzinfo=UTC))
LEASE = timedelta(seconds=120)
LIST = ModelReply(
    tool_calls=[
        ToolCall(
            "l1",
            "list_events",
            {"window_start": "2027-03-01T00:00:00Z", "window_end": "2027-03-08T00:00:00Z"},
        )
    ],
    stop="tool_use",
)


class Crash(BaseException):
    """The process died here."""


class Clock:
    def __init__(self) -> None:
        self.now = datetime.now(UTC)

    def __call__(self) -> datetime:
        return self.now

    def past_lease(self) -> Clock:
        later = Clock()
        later.now = self.now + LEASE + timedelta(seconds=1)
        return later


def crash(_: Sequence[Message]) -> ModelReply:
    raise Crash


def service(
    script: list[Any],
    *,
    store: Store | None = None,
    api: Any = None,
    model: Model | None = None,
    **settings: Any,
) -> tuple[TestClient, TaskWorker]:
    settings.setdefault("background", True)
    app = create_agent_app(
        AgentSettings(_env_file=None, keys=f"{ALICE},{BOB}", **settings),  # type: ignore[call-arg]
        model=model or ScriptedModel(script),
        api=api or api_for(),
        store=store or Store(),
        start_worker=False,
    )
    worker: TaskWorker = app.state.worker
    return TestClient(app), worker


def worker(
    store: Store,
    model: Model | None,
    api: BaskdApi,
    clock: Clock,
    *,
    owner: str,
    max_attempts: int = 2,
    **kwargs: Any,
) -> TaskWorker:
    def make_agent(m: Model, a: BaskdApi) -> Agent:
        return Agent(m, a, store, Limits())

    return TaskWorker(
        store,
        TaskStore(store),
        api,
        model,
        make_agent,
        timedelta(minutes=30),
        lease=LEASE,
        max_attempts=max_attempts,
        owner=owner,
        clock=clock,
        **kwargs,
    )


def submit(client: TestClient, body: dict[str, Any], headers: dict[str, str] = A) -> Any:
    reply = client.post("/v1/tasks", json=body, headers=headers)
    assert reply.status_code == 202, reply.text
    return reply.json()


def task(client: TestClient, tid: str, headers: dict[str, str] = A) -> Any:
    reply = client.get(f"/v1/tasks/{tid}", headers=headers)
    assert reply.status_code == 200, reply.text
    return reply.json()


def proposals(store: Store, cid: str) -> list[tuple[Any, ...]]:
    return store._all("SELECT id, status FROM proposals WHERE conversation_id = ?", cid)


def foreground_proposal(client: TestClient) -> dict[str, Any]:
    cid = client.post("/v1/conversations", headers=A).json()["id"]
    reply = client.post(f"/v1/conversations/{cid}/messages", json={"text": "plan"}, headers=A)
    proposal: dict[str, Any] = reply.json()["proposal"]
    return proposal


class TestHandOff:
    def test_hand_off_leave_and_come_back_to_a_checked_proposal(self) -> None:
        store, api = Store(), api_for()
        client, bg = service([LIST, propose()], store=store, api=api)
        queued = submit(client, {"text": "plan sprint planning tuesday 10am"})
        assert queued["status"] == "queued"
        assert queued["attention"] is False
        client.close()  # the user closes the terminal; the task does not depend on it

        assert bg.run_once() == queued["id"]
        assert bg.run_once() is None

        back, _ = service([], store=store, api=api)  # a new process, same database
        listed = back.get("/v1/tasks", headers=A).json()["tasks"]
        assert [(t["id"], t["status"], t["attention"]) for t in listed] == [
            (queued["id"], "needs_approval", True)
        ]
        seen = task(back, queued["id"])
        assert seen["proposal"]["status"] == "pending"
        assert seen["proposal"]["expires_at"]
        kinds = [e["kind"] for e in seen["events"]]
        assert kinds[:3] == ["queued", "started", "model_call"]
        assert "read" in kinds and kinds[-1] == "needs_approval"
        assert task(back, queued["id"])["attention"] is False  # read once, no longer new

        assert api.list_events(*WINDOW, 5) == []  # nothing written before approval
        p = seen["proposal"]
        done = back.post(
            f"/v1/proposals/{p['id']}/approve", json={"payload_hash": p["payload_hash"]}, headers=A
        )
        assert done.json()["status"] == "executed"
        assert len(api.list_events(*WINDOW, 5)) == 1

    def test_the_worker_thread_picks_tasks_up(self) -> None:
        client, bg = service(
            [ModelReply(text="Your week is free.")], task_poll_seconds=0.01, background=True
        )
        bg.start()
        try:
            tid = submit(client, {"text": "what is on next week"})["id"]
            deadline = time.monotonic() + 10
            while task(client, tid)["status"] in ("queued", "running"):
                assert time.monotonic() < deadline
                time.sleep(0.02)
            done = task(client, tid)
            assert (done["status"], done["message"]) == ("done", "Your week is free.")
        finally:
            bg.stop()

    def test_a_worker_error_does_not_stop_the_loop(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _, bg = service([], task_poll_seconds=0.01)
        calls = []

        def broken() -> str | None:
            calls.append(1)
            if len(calls) > 2:
                bg._stop.set()
            raise RuntimeError("database went away")

        monkeypatch.setattr(bg, "run_once", broken)
        bg._loop()
        assert len(calls) == 3

    def test_needs_input_then_continue_in_the_conversation(self) -> None:
        ask = ModelReply(
            tool_calls=[ToolCall("q", "ask_user", {"question": "Which Tuesday?"})], stop="tool_use"
        )
        client, bg = service([ask, propose()])
        first = submit(client, {"text": "set up planning"})
        bg.run_once()
        waiting = task(client, first["id"])
        assert (waiting["status"], waiting["message"]) == ("needs_input", "Which Tuesday?")
        second = submit(
            client, {"text": "March 2nd", "conversation_id": waiting["conversation_id"]}
        )
        bg.run_once()
        assert task(client, second["id"])["status"] == "needs_approval"

    def test_approval_can_run_in_the_background_and_still_needs_the_hash(self) -> None:
        api = api_for()
        client, bg = service([propose()], api=api)
        p = foreground_proposal(client)
        wrong = client.post(
            "/v1/tasks",
            json={"approve": {"proposal_id": p["id"], "payload_hash": "0" * 64}},
            headers=A,
        )
        assert wrong.status_code == 409
        assert wrong.json()["error"]["code"] == "proposal_changed"
        body = {"approve": {"proposal_id": p["id"], "payload_hash": p["payload_hash"]}}
        queued = submit(client, body)
        assert queued["conversation_id"] == p["conversation_id"]
        bg.run_once()
        done = task(client, queued["id"])
        assert done["status"] == "done"
        assert done["proposal"]["status"] == "executed"
        assert done["result"]["outcome"]["ok"] is True
        assert len(api.list_events(*WINDOW, 5)) == 1
        again = client.post("/v1/tasks", json=body, headers=A)
        assert again.json()["error"]["code"] == "proposal_not_pending"

    def test_a_refused_background_approval_is_reported(self) -> None:
        store = Store()
        client, bg = service([propose()], store=store, proposal_ttl_minutes=1)
        p = foreground_proposal(client)
        queued = submit(
            client, {"approve": {"proposal_id": p["id"], "payload_hash": p["payload_hash"]}}
        )
        store._run(
            "UPDATE proposals SET created_at = ? WHERE id = ?",
            (datetime.now(UTC) - timedelta(hours=1)).isoformat(),
            p["id"],
        )
        bg.run_once()
        done = task(client, queued["id"])
        assert (done["status"], done["result"]["code"]) == ("failed", "proposal_not_pending")
        assert done["proposal"]["status"] == "expired"

    def test_failed_step_in_a_background_approval(self) -> None:
        from baskd.workflow.controlled import FailingDocumentStorage

        client, bg = service([propose()], api=api_for(storage=FailingDocumentStorage()))
        p = foreground_proposal(client)
        queued = submit(
            client, {"approve": {"proposal_id": p["id"], "payload_hash": p["payload_hash"]}}
        )
        bg.run_once()
        done = task(client, queued["id"])
        assert done["status"] == "failed"
        assert "completed steps were kept" in done["message"]


class TestRestart:
    def test_lease_held_means_no_second_worker_and_expiry_means_resume(
        self, tmp_path: Path
    ) -> None:
        db, api, clock = str(tmp_path / "prepd.sqlite3"), api_for(), Clock()
        client, _ = service([], store=Store(db), api=api)
        tid = submit(client, {"text": "plan sprint planning"})["id"]
        with pytest.raises(Crash):
            worker(Store(db), ScriptedModel([LIST, crash]), api, clock, owner="a").run_once()

        restarted = Store(db)
        model = ScriptedModel([propose()])
        assert worker(restarted, model, api, clock, owner="b").run_once() is None  # lease held
        assert worker(restarted, model, api, clock.past_lease(), owner="b").run_once() == tid

        back, _ = service([], store=restarted, api=api)
        done = task(back, tid)
        assert (done["status"], done["attempts"]) == ("needs_approval", 2)
        assert "resumed" in [e["kind"] for e in done["events"]]
        cid = done["conversation_id"]
        assert len(proposals(restarted, cid)) == 1
        users = [m for m in restarted.history(cid) if m["role"] == "user"]
        assert len(users) == 1  # the crashed attempt stored nothing; the rerun stored once

    def test_crash_after_the_proposal_is_stored_does_not_ask_the_model_again(
        self, tmp_path: Path
    ) -> None:
        db, api, clock = str(tmp_path / "prepd.sqlite3"), api_for(), Clock()

        class DiesBeforeSavingMessages(Store):
            def append(self, conversation_id: str, messages: Sequence[Message]) -> None:
                raise Crash

        client, _ = service([], store=Store(db), api=api)
        tid = submit(client, {"text": "plan sprint planning"})["id"]
        dying = DiesBeforeSavingMessages(db)
        with pytest.raises(Crash):
            worker(dying, ScriptedModel([propose()]), api, clock, owner="a").run_once()

        restarted, model = Store(db), ScriptedModel([])
        worker(restarted, model, api, clock.past_lease(), owner="b").run_once()
        assert model.calls == []
        back, _ = service([], store=restarted, api=api)
        done = task(back, tid)
        assert done["status"] == "needs_approval"
        assert done["result"]["recovered"] is True
        [(pid, status)] = proposals(restarted, done["conversation_id"])
        assert (done["proposal"]["id"], status) == (pid, "pending")
        assert "worker restarted" in restarted.history(done["conversation_id"])[-1]["text"]

    def test_crash_after_the_turn_was_stored_finishes_from_it(self, tmp_path: Path) -> None:
        db, api, clock = str(tmp_path / "prepd.sqlite3"), api_for(), Clock()

        class DiesBeforeTheRunRecord(Store):
            def record_run(self, *args: Any) -> str:
                raise Crash

        client, _ = service([], store=Store(db), api=api)
        tid = submit(client, {"text": "what is on next week"})["id"]
        with pytest.raises(Crash):
            worker(
                DiesBeforeTheRunRecord(db),
                ScriptedModel([ModelReply(text="Your week is free.")]),
                api,
                clock,
                owner="a",
            ).run_once()

        restarted, model = Store(db), ScriptedModel([])
        worker(restarted, model, api, clock.past_lease(), owner="b").run_once()
        assert model.calls == []
        back, _ = service([], store=restarted, api=api)
        done = task(back, tid)
        assert (done["status"], done["message"]) == ("done", "Your week is free.")

    def test_interrupted_again_and_again_fails_cleanly(self, tmp_path: Path) -> None:
        db, api, clock = str(tmp_path / "prepd.sqlite3"), api_for(), Clock()
        client, _ = service([], store=Store(db), api=api)
        tid = submit(client, {"text": "plan"})["id"]
        for owner in ("a", "b"):
            with pytest.raises(Crash):
                worker(Store(db), ScriptedModel([crash]), api, clock, owner=owner).run_once()
            clock = clock.past_lease()
        model = ScriptedModel([propose()])
        worker(Store(db), model, api, clock, owner="c", max_attempts=2).run_once()
        back, _ = service([], store=Store(db), api=api)
        done = task(back, tid)
        assert (done["status"], done["result"]["code"]) == ("failed", "interrupted")
        assert model.calls == []
        assert proposals(Store(db), done["conversation_id"]) == []

    def test_crash_after_the_write_is_reported_uncertain_and_not_sent_again(
        self, tmp_path: Path
    ) -> None:
        db, clock = str(tmp_path / "prepd.sqlite3"), Clock()
        api = api_for()
        sent: list[dict[str, Any]] = []

        class DiesAfterTheWrite:
            def list_events(self, *args: Any) -> list[dict[str, Any]]:
                return api.list_events(*args)

            def get_event(self, event_id: str) -> dict[str, Any]:
                return api.get_event(event_id)

            def meeting_prep(self, payload: dict[str, Any]) -> dict[str, Any]:
                api.meeting_prep(payload)  # the provider accepted it...
                raise Crash  # ...and the worker died before hearing back

        class Counting(HttpBaskdApi):
            def meeting_prep(self, payload: dict[str, Any]) -> dict[str, Any]:
                sent.append(payload)
                return super().meeting_prep(payload)

        client, _ = service([propose()], store=Store(db), api=api)
        p = foreground_proposal(client)
        tid = submit(
            client, {"approve": {"proposal_id": p["id"], "payload_hash": p["payload_hash"]}}
        )["id"]
        with pytest.raises(Crash):
            worker(Store(db), None, DiesAfterTheWrite(), clock, owner="a").run_once()

        restarted = Store(db)
        counting = Counting(api._client)
        worker(restarted, None, counting, clock.past_lease(), owner="b").run_once()
        assert sent == []  # not retried blindly
        back, _ = service([], store=restarted, api=api)
        done = task(back, tid)
        assert (done["status"], done["result"]["code"]) == ("failed", "outcome_uncertain")
        [event] = api.list_events(*WINDOW, 5)
        assert event["id"] in done["message"]
        assert done["proposal"]["status"] == "failed"
        assert done["proposal"]["outcome"]["uncertain"] is True
        assert done["proposal"]["outcome"]["links"] == {"event_id": event["id"]}
        assert "result is unknown" in restarted.history(p["conversation_id"])[-1]["text"]

    def test_uncertain_write_when_the_calendar_cannot_be_checked_either(
        self, tmp_path: Path
    ) -> None:
        from baskd.agent.api_client import ApiError

        db, clock, api = str(tmp_path / "prepd.sqlite3"), Clock(), api_for()

        class Down:
            def list_events(self, *args: Any) -> list[dict[str, Any]]:
                raise ApiError(503, "unavailable", "down", reached=False)

            def get_event(self, event_id: str) -> dict[str, Any]:
                raise AssertionError

            def meeting_prep(self, payload: dict[str, Any]) -> dict[str, Any]:
                raise AssertionError

        client, _ = service([propose()], store=Store(db), api=api)
        p = foreground_proposal(client)
        tid = submit(
            client, {"approve": {"proposal_id": p["id"], "payload_hash": p["payload_hash"]}}
        )["id"]
        Store(db).transition("alice", p["id"], "pending", "executing")  # the dead worker's CAS
        TaskStore(Store(db)).claim(tid, "a", clock(), LEASE)
        worker(Store(db), None, Down(), clock.past_lease(), owner="b").run_once()
        done = task(client, tid)
        assert "could not be checked" in done["message"]
        assert done["proposal"]["outcome"]["links"] == {}

    def test_crash_before_the_write_resumes_the_approval(self, tmp_path: Path) -> None:
        db, clock, api = str(tmp_path / "prepd.sqlite3"), Clock(), api_for()

        class DiesWhileChecking:
            def list_events(self, *args: Any) -> list[dict[str, Any]]:
                raise Crash  # the duplicate check, before the proposal is marked executing

            def get_event(self, event_id: str) -> dict[str, Any]:
                raise AssertionError

            def meeting_prep(self, payload: dict[str, Any]) -> dict[str, Any]:
                raise AssertionError

        client, _ = service([propose()], store=Store(db), api=api)
        p = foreground_proposal(client)
        tid = submit(
            client, {"approve": {"proposal_id": p["id"], "payload_hash": p["payload_hash"]}}
        )["id"]
        with pytest.raises(Crash):
            worker(Store(db), None, DiesWhileChecking(), clock, owner="a").run_once()
        worker(Store(db), None, api, clock.past_lease(), owner="b").run_once()
        done = task(client, tid)
        assert (done["status"], done["proposal"]["status"]) == ("done", "executed")
        assert len(api.list_events(*WINDOW, 5)) == 1

    def test_crash_after_the_write_was_recorded_finishes_without_resending(
        self, tmp_path: Path
    ) -> None:
        db, clock, api = str(tmp_path / "prepd.sqlite3"), Clock(), api_for()

        class DiesAfterRecording(Store):
            def append(self, conversation_id: str, messages: Sequence[Message]) -> None:
                if str(messages[0].get("text", "")).startswith("[app] Proposal"):
                    raise Crash
                super().append(conversation_id, messages)

        client, _ = service([propose()], store=Store(db), api=api)
        p = foreground_proposal(client)
        tid = submit(
            client, {"approve": {"proposal_id": p["id"], "payload_hash": p["payload_hash"]}}
        )["id"]
        with pytest.raises(Crash):
            worker(DiesAfterRecording(db), None, api, clock, owner="a").run_once()
        worker(Store(db), None, api, clock.past_lease(), owner="b").run_once()
        done = task(client, tid)
        assert done["status"] == "done"
        assert "nothing was sent twice" in done["message"]
        assert len(api.list_events(*WINDOW, 5)) == 1


class TestCancel:
    def test_cancel_while_queued_runs_nothing(self) -> None:
        model = ScriptedModel([propose()])
        client, bg = service([], model=model)
        tid = submit(client, {"text": "plan"})["id"]
        cancelled = client.post(f"/v1/tasks/{tid}/cancel", headers=A).json()
        assert (cancelled["status"], cancelled["message"]) == (
            "cancelled",
            "Cancelled before it ran. Nothing was changed.",
        )
        assert bg.run_once() is None
        assert model.calls == []
        again = client.post(f"/v1/tasks/{tid}/cancel", headers=A)  # safe to repeat
        assert again.json()["status"] == "cancelled"

    def test_cancel_while_running_stops_before_the_next_step(self) -> None:
        holder: dict[str, Any] = {}

        def cancel_then_read(_: Sequence[Message]) -> ModelReply:
            reply = holder["client"].post(f"/v1/tasks/{holder['tid']}/cancel", headers=A).json()
            assert (reply["status"], reply["cancel_requested"]) == ("running", True)
            assert reply["message"] == "Cancelling: stops before its next step."
            return LIST

        store, api = Store(), api_for()
        client, bg = service([cancel_then_read, propose()], store=store, api=api)
        holder["client"] = client
        holder["tid"] = tid = submit(client, {"text": "plan"})["id"]
        bg.run_once()
        done = task(client, tid)
        assert done["status"] == "cancelled"
        assert "Nothing was changed" in done["message"]
        assert proposals(store, done["conversation_id"]) == []
        assert store.history(done["conversation_id"]) == []  # the partial turn is dropped
        assert "read" not in [e["kind"] for e in done["events"]]

    def test_cancel_arriving_with_the_proposal_withdraws_it(self) -> None:
        holder: dict[str, Any] = {}

        def cancel_then_propose(_: Sequence[Message]) -> ModelReply:
            holder["client"].post(f"/v1/tasks/{holder['tid']}/cancel", headers=A)
            return propose()

        store = Store()
        client, bg = service([cancel_then_propose], store=store)
        holder["client"] = client
        holder["tid"] = tid = submit(client, {"text": "plan"})["id"]
        bg.run_once()
        done = task(client, tid)
        assert done["status"] == "cancelled"
        assert [s for _, s in proposals(store, done["conversation_id"])] == ["cancelled"]

    def test_cancel_while_waiting_for_approval_withdraws_the_proposal(self) -> None:
        client, bg = service([propose()])
        tid = submit(client, {"text": "plan"})["id"]
        bg.run_once()
        p = task(client, tid)["proposal"]
        done = client.post(f"/v1/tasks/{tid}/cancel", headers=A).json()
        assert done["status"] == "cancelled"
        assert done["proposal"]["status"] == "cancelled"
        refused = client.post(
            f"/v1/proposals/{p['id']}/approve", json={"payload_hash": p["payload_hash"]}, headers=A
        )
        assert refused.json()["error"]["code"] == "proposal_not_pending"

    def test_cancel_after_it_finished_changes_nothing(self) -> None:
        client, bg = service([ModelReply(text="Free.")])
        tid = submit(client, {"text": "x"})["id"]
        bg.run_once()
        assert client.post(f"/v1/tasks/{tid}/cancel", headers=A).json()["status"] == "done"

    def test_cancelled_approval_task_leaves_the_proposal_pending(self) -> None:
        api = api_for()
        client, _ = service([propose()], api=api)
        p = foreground_proposal(client)
        tid = submit(
            client, {"approve": {"proposal_id": p["id"], "payload_hash": p["payload_hash"]}}
        )["id"]
        clock = Clock()
        store: Store = client.app.state.store  # type: ignore[attr-defined]
        TaskStore(store).claim(tid, "a", clock(), LEASE)  # running, then the user cancels
        client.post(f"/v1/tasks/{tid}/cancel", headers=A)
        worker(store, None, api, clock.past_lease(), owner="b").run_once()
        done = task(client, tid)
        assert done["status"] == "cancelled"
        assert done["proposal"]["status"] == "pending"
        assert api.list_events(*WINDOW, 5) == []

    def test_cancel_during_the_write_does_not_undo_it(self) -> None:
        api = api_for()
        holder: dict[str, Any] = {}

        class CancelsMidWrite:
            def list_events(self, *args: Any) -> list[dict[str, Any]]:
                return api.list_events(*args)

            def get_event(self, event_id: str) -> dict[str, Any]:
                return api.get_event(event_id)

            def meeting_prep(self, payload: dict[str, Any]) -> dict[str, Any]:
                holder["client"].post(f"/v1/tasks/{holder['tid']}/cancel", headers=A)
                return api.meeting_prep(payload)

        client, bg = service([propose()], api=CancelsMidWrite())
        holder["client"] = client
        p = foreground_proposal(client)
        holder["tid"] = tid = submit(
            client, {"approve": {"proposal_id": p["id"], "payload_hash": p["payload_hash"]}}
        )["id"]
        bg.run_once()
        done = task(client, tid)
        assert done["status"] == "done", (done["events"], done["result"])
        assert "were not undone" in done["message"]

    def test_cancelling_the_conversation_stops_a_background_turn(self) -> None:
        holder: dict[str, Any] = {}

        def cancel_conversation(_: Sequence[Message]) -> ModelReply:
            cid = holder["cid"]
            holder["client"].post(f"/v1/conversations/{cid}/cancel", headers=A)
            return ModelReply(tool_calls=[ToolCall("x", "nope", {})], stop="tool_use")

        client, bg = service([cancel_conversation])
        holder["client"] = client
        queued = submit(client, {"text": "plan"})
        holder["cid"] = queued["conversation_id"]
        bg.run_once()
        assert task(client, queued["id"])["status"] == "cancelled"
        refused = client.post(
            "/v1/tasks", json={"text": "x", "conversation_id": queued["conversation_id"]}, headers=A
        )
        assert refused.json()["error"]["code"] == "conversation_cancelled"

    def test_conversation_cancelled_before_the_worker_starts(self) -> None:
        client, bg = service([propose()])
        queued = submit(client, {"text": "plan"})
        client.post(f"/v1/conversations/{queued['conversation_id']}/cancel", headers=A)
        bg.run_once()
        assert task(client, queued["id"])["status"] == "cancelled"


class TestIsolation:
    def test_another_users_task_looks_missing(self) -> None:
        client, bg = service([propose()])
        queued = submit(client, {"text": "plan"})
        tid, cid = queued["id"], queued["conversation_id"]
        assert client.get(f"/v1/tasks/{tid}", headers=B).status_code == 404
        assert client.post(f"/v1/tasks/{tid}/cancel", headers=B).status_code == 404
        assert client.get("/v1/tasks", headers=B).json()["tasks"] == []
        other = client.post("/v1/tasks", json={"text": "x", "conversation_id": cid}, headers=B)
        assert other.status_code == 404
        bg.run_once()
        p = task(client, tid)["proposal"]
        steal = client.post(
            "/v1/tasks",
            json={"approve": {"proposal_id": p["id"], "payload_hash": p["payload_hash"]}},
            headers=B,
        )
        assert steal.status_code == 404
        assert client.get("/v1/tasks", headers=A).json()["tasks"][0]["status"] == "needs_approval"

    def test_auth_required(self) -> None:
        client, _ = service([])
        assert client.post("/v1/tasks", json={"text": "x"}).status_code == 401
        assert client.get("/v1/tasks").status_code == 401

    def test_background_turns_cannot_write(self) -> None:
        from baskd.agent.tasks import _ReadOnlyApi

        api = _ReadOnlyApi(api_for(), None)  # type: ignore[arg-type]
        with pytest.raises(Exception, match="cannot write"):
            api.meeting_prep({})


class TestLimits:
    def test_too_many_active_tasks_is_429(self) -> None:
        client, _ = service([], max_active_tasks=1)
        submit(client, {"text": "one"})
        reply = client.post("/v1/tasks", json={"text": "two"}, headers=A)
        assert reply.status_code == 429
        assert reply.json()["error"] == {
            "code": "too_many_tasks",
            "message": reply.json()["error"]["message"],
            "retryable": True,
        }
        assert client.post("/v1/tasks", json={"text": "bob's"}, headers=B).status_code == 202

    def test_one_turn_at_a_time_per_conversation(self) -> None:
        client, _ = service([])
        cid = submit(client, {"text": "one"})["conversation_id"]
        busy = client.post("/v1/tasks", json={"text": "two", "conversation_id": cid}, headers=A)
        assert busy.json()["error"]["code"] == "conversation_busy"

    def test_model_call_limit_stops_a_background_turn(self) -> None:
        loop = ModelReply(tool_calls=[ToolCall("x", "nope", {})], stop="tool_use")
        model = ScriptedModel([loop] * 10)
        client, bg = service([], model=model, max_model_calls=2)
        tid = submit(client, {"text": "plan"})["id"]
        bg.run_once()
        done = task(client, tid)
        assert (done["status"], done["result"]["code"]) == ("failed", "stopped")
        assert "more steps" in done["message"]
        assert len(model.calls) == 2

    def test_model_outage_fails_the_task_without_changes(self) -> None:
        def down(_: Any) -> ModelReply:
            raise ModelUnavailable("down")

        client, bg = service([down])
        tid = submit(client, {"text": "plan"})["id"]
        bg.run_once()
        assert task(client, tid)["result"]["code"] == "model_unavailable"

    def test_unexpected_error_fails_the_task_instead_of_sticking(self) -> None:
        def boom(_: Any) -> ModelReply:
            raise KeyError("bug")

        client, bg = service([boom])
        tid = submit(client, {"text": "plan"})["id"]
        bg.run_once()
        done = task(client, tid)
        assert (done["status"], done["result"]["code"]) == ("failed", "agent_error")

    def test_switches_and_missing_model(self) -> None:
        off, _ = service([], background=False)
        assert off.post("/v1/tasks", json={"text": "x"}, headers=A).json()["error"]["code"] == (
            "background_disabled"
        )
        paused, _ = service([], disable_agent=True)
        assert paused.post("/v1/tasks", json={"text": "x"}, headers=A).status_code == 503
        no_writes, _ = service([], disable_writes=True)
        body = {"approve": {"proposal_id": "p", "payload_hash": "0" * 64}}
        assert no_writes.post("/v1/tasks", json=body, headers=A).json()["error"]["code"] == (
            "writes_disabled"
        )
        app = create_agent_app(
            AgentSettings(_env_file=None, keys=ALICE, background=True),  # type: ignore[call-arg]
            api=api_for(),
            store=Store(),
            start_worker=False,
        )
        none = TestClient(app).post("/v1/tasks", json={"text": "x"}, headers=A)
        assert none.json()["error"]["code"] == "model_unavailable"

    def test_switches_turned_on_after_submission_stop_the_worker(self) -> None:
        store, api, clock = Store(), api_for(), Clock()
        client, _ = service([propose()], store=store, api=api)
        p = foreground_proposal(client)
        turn = submit(client, {"text": "plan"})["id"]
        approval = submit(
            client, {"approve": {"proposal_id": p["id"], "payload_hash": p["payload_hash"]}}
        )["id"]
        paused = worker(
            store, ScriptedModel([]), api, clock, owner="w", agent_disabled=True,
            writes_disabled=True,
        )  # fmt: skip
        paused.run_once()
        paused.run_once()
        assert task(client, turn)["result"]["code"] == "agent_disabled"
        assert task(client, approval)["result"]["code"] == "writes_disabled"
        assert api.list_events(*WINDOW, 5) == []

    def test_invalid_bodies_are_422(self) -> None:
        client, _ = service([])
        for body in (
            {},
            {"text": "x", "approve": {"proposal_id": "p", "payload_hash": "0" * 64}},
            {"approve": {"proposal_id": "p", "payload_hash": "0" * 64}, "conversation_id": "c"},
        ):
            assert client.post("/v1/tasks", json=body, headers=A).status_code == 422

    def test_unknown_proposal_or_task(self) -> None:
        client, _ = service([])
        body = {"approve": {"proposal_id": "nope", "payload_hash": "0" * 64}}
        assert client.post("/v1/tasks", json=body, headers=A).status_code == 404
        assert client.get("/v1/tasks/nope", headers=A).status_code == 404
        assert client.post("/v1/tasks/nope/cancel", headers=A).status_code == 404


class TestIdempotency:
    def test_same_key_same_request_is_one_task(self) -> None:
        client, _ = service([])
        headers = A | {"Idempotency-Key": "k1"}
        body = {"text": "plan sprint planning"}
        first = submit(client, body, headers)
        assert submit(client, body, headers)["id"] == first["id"]
        assert len(client.get("/v1/tasks", headers=A).json()["tasks"]) == 1
        other = client.post("/v1/tasks", json={"text": "something else"}, headers=headers)
        assert other.status_code == 409
        assert other.json()["error"]["code"] == "idempotency_key_reused"
        bobs = submit(client, body, B | {"Idempotency-Key": "k1"})  # keys are per user
        assert bobs["id"] != first["id"]

    def test_concurrent_submissions_with_one_key_make_one_task(self) -> None:
        store = Store()
        tasks = TaskStore(store)
        now = datetime.now(UTC)
        args = {"digest": "d" * 64, "idempotency_key": "k", "now": now}
        first = tasks.create("alice", "c1", "turn", {"text": "x"}, **args)  # type: ignore[arg-type]
        # The second request passed the lookup before the first one inserted.
        second = tasks.create("alice", "c2", "turn", {"text": "x"}, **args)  # type: ignore[arg-type]
        assert second.id == first.id


PG_URL = os.environ.get("BASKD_AGENT_TEST_DATABASE_URL")


@pytest.fixture(params=["sqlite", "postgres"])
def location(request: pytest.FixtureRequest, tmp_path: Path) -> str:
    if request.param == "sqlite":
        return str(tmp_path / "prepd.sqlite3")
    if not PG_URL:
        pytest.skip("BASKD_AGENT_TEST_DATABASE_URL is not set")
    return PG_URL


def new_task(tasks: TaskStore, user: str, key: str | None = None) -> str:
    created = tasks.create(
        user,
        "c-" + uuid.uuid4().hex,
        "turn",
        {"text": "x"},
        digest=uuid.uuid4().hex,
        idempotency_key=key,
        now=datetime.now(UTC),
    )
    return created.id


class TestTaskStoreOnBothDatabases:
    """The new SQL, on SQLite and (with BASKD_AGENT_TEST_DATABASE_URL) PostgreSQL."""

    def test_only_one_worker_wins_a_claim_until_the_lease_runs_out(self, location: str) -> None:
        tasks, user = TaskStore(Store(location)), "u-" + uuid.uuid4().hex[:12]
        tid = new_task(tasks, user)
        now = datetime.now(UTC)
        first = tasks.claim(tid, "a", now, LEASE)
        assert first is not None and first.attempts == 1 and first.lease_owner == "a"
        assert tasks.claim(tid, "b", now, LEASE) is None
        assert tid not in tasks.claimable(now, limit=1000)
        assert tasks.renew(tid, "a", now, LEASE)
        assert not tasks.renew(tid, "b", now, LEASE)

        later = now + LEASE + timedelta(seconds=1)
        assert tid in tasks.claimable(later, limit=1000)
        second = TaskStore(Store(location)).claim(tid, "b", later, LEASE)  # another process
        assert second is not None and second.attempts == 2
        assert second.first_started_at == first.first_started_at
        assert not tasks.renew(tid, "a", later, LEASE)  # the old worker lost it...
        assert not tasks.finish(tid, "a", "done", {}, later)  # ...and cannot write a result
        assert tasks.finish(tid, "b", "done", {"message": "ok"}, later)
        done = tasks.get(user, tid)
        assert done is not None and (done.status, done.lease_owner) == ("done", None)

    def test_tasks_are_private_and_keys_are_per_user(self, location: str) -> None:
        tasks = TaskStore(Store(location))
        alice, bob = "u-" + uuid.uuid4().hex[:12], "u-" + uuid.uuid4().hex[:12]
        tid = new_task(tasks, alice, key="same")
        assert new_task(tasks, bob, key="same") != tid
        assert tasks.get(bob, tid) is None
        assert [t.id for t in tasks.for_user(alice)] == [tid]
        assert tasks.active_count(alice) == 1
        with pytest.raises(TaskError):
            tasks.request_cancel(bob, tid, datetime.now(UTC))
        with pytest.raises(TaskError):
            tasks.by_key(alice, "same", "other digest")

    def test_cancel_states_and_events_in_order(self, location: str) -> None:
        tasks, user = TaskStore(Store(location)), "u-" + uuid.uuid4().hex[:12]
        queued, running = new_task(tasks, user), new_task(tasks, user)
        now = datetime.now(UTC)
        tasks.claim(running, "a", now, LEASE)
        assert tasks.request_cancel(user, queued, now) == "cancelled"
        assert tasks.request_cancel(user, queued, now) == "cancelled"
        assert tasks.request_cancel(user, running, now) == "running"
        assert tasks.cancel_requested(running)
        assert [e["kind"] for e in tasks.events(running)] == ["queued", "cancel_requested"]
        tasks.mark_seen(user, queued)
        seen = tasks.get(user, queued)
        assert seen is not None and seen.seen and seen.status == "cancelled"

    def test_reconciliation_reads(self, location: str) -> None:
        store, user = Store(location), "u-" + uuid.uuid4().hex[:12]
        tasks = TaskStore(store)
        cid = store.create_conversation(user)
        tid = tasks.create(
            user, cid, "turn", {"text": "x"}, digest="d", idempotency_key=None, now=Clock()()
        ).id
        assert tasks.conversation_busy(cid)
        started = datetime.now(UTC)
        tasks.claim(tid, "a", started, LEASE)
        tasks.set_base_history(tid, "a", 3)
        tasks.set_base_history(tid, "a", 7)  # only the first attempt's length counts
        claimed = tasks.get(user, tid)
        assert claimed is not None and claimed.base_history == 3
        assert tasks.proposals_since(user, cid, started) == []
        client, _ = service([propose()], store=store)
        p = foreground_proposal(client)  # alice's, in her own conversation
        assert tasks.proposals_since("alice", p["conversation_id"], started) == [p["id"]]
        later = datetime.now(UTC) + timedelta(seconds=1)
        assert tasks.proposals_since("alice", p["conversation_id"], later) == []
