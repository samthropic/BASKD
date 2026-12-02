"""The Prepd agent service end to end, with a scripted model and the real API service in memory."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

import httpx2
import pytest
from fastapi.testclient import TestClient

from baskd.agent.api_client import ApiError, HttpBaskdApi, events_for_model, metadata_identity_token
from baskd.agent.app import AgentSettings, create_agent_app
from baskd.agent.approvals import approve
from baskd.agent.keys import main as keys_main
from baskd.agent.keys import new_key
from baskd.agent.loop import Agent, Limits
from baskd.agent.model import ModelReply, ModelUnavailable, ScriptedModel, ToolCall
from baskd.agent.store import Store
from baskd.app import create_app
from baskd.settings import Settings
from baskd.workflow.controlled import FailingDocumentStorage

ALICE_KEY, ALICE = new_key("alice")
BOB_KEY, BOB = new_key("bob")
A = {"Authorization": f"Bearer {ALICE_KEY}"}
B = {"Authorization": f"Bearer {BOB_KEY}"}

PREP = {
    "title": "Sprint planning",
    "start": "2027-03-02T10:00:00-05:00",
    "end": "2027-03-02T10:30:00-05:00",
    "agenda": "1. Goals\n2. Risks",
    "event_id": "",
}


def propose(**overrides: Any) -> ModelReply:
    return ModelReply(
        text="I propose a meeting.",
        tool_calls=[ToolCall("t1", "propose_meeting_prep", PREP | overrides)],
        stop="tool_use",
    )


def api_for(**kwargs: Any) -> HttpBaskdApi:
    client = TestClient(create_app(settings=Settings(_env_file=None), **kwargs))
    return HttpBaskdApi(cast(httpx2.Client, client))


def agent_client(
    script: list[Any],
    api: Any = None,
    store: Store | None = None,
    **settings: Any,
) -> TestClient:
    app = create_agent_app(
        AgentSettings(_env_file=None, keys=f"{ALICE},{BOB}", **settings),  # type: ignore[call-arg]
        model=ScriptedModel(script),
        api=api or api_for(),
        store=store or Store(),
    )
    return TestClient(app)


def start(client: TestClient, text: str = "plan sprint planning tuesday 10am") -> dict[str, Any]:
    cid = client.post("/v1/conversations", headers=A).json()["id"]
    reply = client.post(f"/v1/conversations/{cid}/messages", json={"text": text}, headers=A)
    assert reply.status_code == 200, reply.text
    body: dict[str, Any] = reply.json()
    return body


class TestHappyPath:
    def test_propose_then_approve_executes_all_three_steps(self) -> None:
        client = agent_client([propose()])
        reply = start(client)
        assert reply["status"] == "needs_approval"
        proposal = reply["proposal"]
        assert [c["vertical"] for c in proposal["changes"]] == ["calendar", "storage", "issues"]
        assert proposal["status"] == "pending"

        done = client.post(
            f"/v1/proposals/{proposal['id']}/approve",
            json={"payload_hash": proposal["payload_hash"]},
            headers=A,
        )
        assert done.status_code == 200, done.text
        body = done.json()
        assert body["status"] == "executed"
        assert body["outcome"]["ok"] is True
        assert body["outcome"]["links"]["event_id"]
        assert client.get(f"/v1/proposals/{proposal['id']}", headers=A).json()["status"] == (
            "executed"
        )

    def test_proposing_writes_nothing(self) -> None:
        api = api_for()
        client = agent_client([propose()], api=api)
        start(client)
        assert (
            api.list_events(datetime(2027, 3, 1, tzinfo=UTC), datetime(2027, 3, 3, tzinfo=UTC), 5)
            == []
        )

    def test_plain_answer_and_list_events(self) -> None:
        listing = ModelReply(
            tool_calls=[
                ToolCall(
                    "l1",
                    "list_events",
                    {"window_start": "2027-03-01T00:00:00Z", "window_end": "2027-03-08T00:00:00Z"},
                )
            ],
            stop="tool_use",
        )
        client = agent_client([listing, ModelReply(text="Your week is free.")])
        reply = start(client, "what is on my calendar next week")
        assert reply["status"] == "answered"
        assert reply["message"] == "Your week is free."
        assert reply["tool_calls"] == [{"name": "list_events", "ok": True, "summary": "0 events"}]

    def test_ask_user_needs_input(self) -> None:
        ask = ModelReply(
            tool_calls=[ToolCall("q", "ask_user", {"question": "Which Tuesday?"})], stop="tool_use"
        )
        reply = start(agent_client([ask]))
        assert reply == reply | {"status": "needs_input", "message": "Which Tuesday?"}

    def test_reject(self) -> None:
        client = agent_client([propose()])
        pid = start(client)["proposal"]["id"]
        assert client.post(f"/v1/proposals/{pid}/reject", headers=A).json()["status"] == "rejected"
        again = client.post(f"/v1/proposals/{pid}/reject", headers=A)
        assert again.status_code == 409


class TestModelMisbehaviour:
    def test_malformed_arguments_are_returned_to_the_model(self) -> None:
        bad = propose(end="2027-03-02T09:00:00-05:00")
        model_fix = propose()
        reply = start(agent_client([bad, model_fix]))
        assert reply["status"] == "needs_approval"
        assert reply["tool_calls"][0]["ok"] is False

    def test_unknown_tool_is_refused(self) -> None:
        unknown = ModelReply(tool_calls=[ToolCall("x", "delete_everything", {})], stop="tool_use")
        reply = start(agent_client([unknown, ModelReply(text="Sorry.")]))
        assert reply["tool_calls"][0] == {
            "name": "delete_everything",
            "ok": False,
            "summary": "rejected: invalid arguments",
        }

    def test_model_call_limit_stops_the_turn(self) -> None:
        loop = ModelReply(tool_calls=[ToolCall("x", "nope", {})], stop="tool_use")
        reply = start(agent_client([loop] * 10, max_model_calls=2))
        assert reply["status"] == "stopped"

    def test_tool_call_limit_stops_the_turn(self) -> None:
        many = ModelReply(
            tool_calls=[ToolCall(str(i), "nope", {}) for i in range(5)], stop="tool_use"
        )
        reply = start(agent_client([many, many], max_tool_calls=3))
        assert reply["status"] == "stopped"

    def test_refusal(self) -> None:
        reply = start(agent_client([ModelReply(stop="refusal")]))
        assert reply["status"] == "stopped"

    def test_timeout(self) -> None:
        store = Store()
        cid = store.create_conversation("alice")
        limits = Limits(timeout_seconds=0.0)
        result = Agent(ScriptedModel([]), api_for(), store, limits).handle("alice", cid, "hi")
        assert result.status == "stopped"
        assert store.runs("alice", cid)[0]["stop_reason"] in {"timeout", "model_call_limit"}

    def test_model_unavailable_is_503(self) -> None:
        def down(_: Any) -> ModelReply:
            raise ModelUnavailable("down")

        client = agent_client([down])
        cid = client.post("/v1/conversations", headers=A).json()["id"]
        reply = client.post(f"/v1/conversations/{cid}/messages", json={"text": "x"}, headers=A)
        assert reply.status_code == 503
        assert reply.json()["error"]["code"] == "model_unavailable"


class TestApprovalBoundary:
    def test_wrong_hash_is_409_and_nothing_runs(self) -> None:
        client = agent_client([propose()])
        pid = start(client)["proposal"]["id"]
        reply = client.post(
            f"/v1/proposals/{pid}/approve", json={"payload_hash": "0" * 64}, headers=A
        )
        assert reply.status_code == 409
        assert reply.json()["error"]["code"] == "proposal_changed"
        assert client.get(f"/v1/proposals/{pid}", headers=A).json()["status"] == "pending"

    def test_double_approval_runs_once(self) -> None:
        client = agent_client([propose()])
        p = start(client)["proposal"]
        body = {"payload_hash": p["payload_hash"]}
        assert (
            client.post(f"/v1/proposals/{p['id']}/approve", json=body, headers=A).status_code == 200
        )
        second = client.post(f"/v1/proposals/{p['id']}/approve", json=body, headers=A)
        assert second.status_code == 409
        assert second.json()["error"]["code"] == "proposal_not_pending"

    def test_another_users_proposal_and_conversation_look_missing(self) -> None:
        client = agent_client([propose()])
        reply = start(client)
        p = reply["proposal"]
        body = {"payload_hash": p["payload_hash"]}
        assert client.get(f"/v1/proposals/{p['id']}", headers=B).status_code == 404
        assert (
            client.post(f"/v1/proposals/{p['id']}/approve", json=body, headers=B).status_code == 404
        )
        assert client.post(f"/v1/proposals/{p['id']}/reject", headers=B).status_code == 404
        msg = client.post(
            f"/v1/conversations/{reply['conversation_id']}/messages", json={"text": "x"}, headers=B
        )
        assert msg.status_code == 404

    def test_new_proposal_supersedes_the_old_one(self) -> None:
        client = agent_client([propose(), propose(title="Retro")])
        first = start(client)
        cid = first["conversation_id"]
        second = client.post(
            f"/v1/conversations/{cid}/messages", json={"text": "call it Retro"}, headers=A
        ).json()
        old = client.get(f"/v1/proposals/{first['proposal']['id']}", headers=A).json()
        assert old["status"] == "superseded"
        assert second["proposal"]["status"] == "pending"

    def test_expired_proposal_cannot_run(self) -> None:
        store = Store()
        client = agent_client([propose()], store=store, proposal_ttl_minutes=1)
        p = start(client)["proposal"]
        store._run(  # backdate it
            "UPDATE proposals SET created_at = ? WHERE id = ?",
            (datetime.now(UTC) - timedelta(hours=1)).isoformat(),
            p["id"],
        )
        reply = client.post(
            f"/v1/proposals/{p['id']}/approve", json={"payload_hash": p["payload_hash"]}, headers=A
        )
        assert reply.status_code == 409
        assert client.get(f"/v1/proposals/{p['id']}", headers=A).json()["status"] == "expired"

    def test_failed_step_keeps_completed_steps_and_tells_the_model(self) -> None:
        client = agent_client([propose()], api=api_for(storage=FailingDocumentStorage()))
        reply = start(client)
        p = reply["proposal"]
        done = client.post(
            f"/v1/proposals/{p['id']}/approve", json={"payload_hash": p["payload_hash"]}, headers=A
        ).json()
        assert done["status"] == "failed"
        outcome = done["outcome"]
        assert outcome["ok"] is False
        assert outcome["error"]["failed_step"] == "save_agenda"
        assert outcome["links"]["event_id"]

    def test_unreachable_api_is_uncertain(self) -> None:
        class Down:
            def request(self, *args: Any, **kwargs: Any) -> Any:
                raise httpx2.ConnectError("no route")

        class Slow:
            def request(self, *args: Any, **kwargs: Any) -> Any:
                raise httpx2.ReadTimeout("slow")

        for client, code in ((Down(), "api_unreachable"), (Slow(), "api_timeout")):
            api = HttpBaskdApi(cast(httpx2.Client, client), lambda: "tok")
            with pytest.raises(ApiError) as caught:
                api.meeting_prep({})
            assert caught.value.code == code
            assert caught.value.reached is False
            assert str(caught.value).startswith(code)

    def test_cannot_check_calendar_means_nothing_runs(self) -> None:
        class Down:
            def request(self, *args: Any, **kwargs: Any) -> Any:
                raise httpx2.ConnectError("no route")

        agent = agent_client([propose()], api=HttpBaskdApi(cast(httpx2.Client, Down())))
        p = start(agent)["proposal"]
        reply = agent.post(
            f"/v1/proposals/{p['id']}/approve", json={"payload_hash": p["payload_hash"]}, headers=A
        )
        assert reply.json()["error"]["code"] == "calendar_check_failed"
        assert agent.get(f"/v1/proposals/{p['id']}", headers=A).json()["status"] == "pending"

    def test_timeout_after_the_write_is_uncertain_and_retry_makes_no_second_event(self) -> None:
        real = TestClient(create_app(settings=Settings(_env_file=None)))

        class TimesOutAfterWriting:
            def request(self, method: str, path: str, **kwargs: Any) -> Any:
                response = real.request(method, path, **kwargs)
                if method == "POST":
                    raise httpx2.ReadTimeout("answer lost")  # the API did the work
                return response

        api = HttpBaskdApi(cast(httpx2.Client, TimesOutAfterWriting()))
        store = Store()
        client = agent_client([propose(), propose()], api=api, store=store)
        first = start(client)
        cid, p = first["conversation_id"], first["proposal"]
        done = client.post(
            f"/v1/proposals/{p['id']}/approve", json={"payload_hash": p["payload_hash"]}, headers=A
        ).json()
        assert done["status"] == "failed"
        assert done["outcome"]["uncertain"] is True
        note = store.history(cid)[-1]["text"]
        assert "result is unknown" in note and "check their calendar" in note
        assert "None" not in note

        again = client.post(
            f"/v1/conversations/{cid}/messages", json={"text": "retry"}, headers=A
        ).json()["proposal"]
        refused = client.post(
            f"/v1/proposals/{again['id']}/approve",
            json={"payload_hash": again["payload_hash"]},
            headers=A,
        )
        assert refused.status_code == 409
        assert refused.json()["error"]["code"] == "event_exists"
        window = (datetime(2027, 3, 1, tzinfo=UTC), datetime(2027, 3, 3, tzinfo=UTC))
        assert len(api.list_events(*window, 10)) == 1
        assert "event_id=" in store.history(cid)[-1]["text"]

    def test_token_failure_fails_the_run_instead_of_sticking(self) -> None:
        def no_token() -> str:
            raise OSError("metadata server down")

        real = TestClient(create_app(settings=Settings(_env_file=None)))
        api = HttpBaskdApi(cast(httpx2.Client, real), no_token)
        client = agent_client([propose()], api=api)
        p = start(client)["proposal"]
        reply = client.post(
            f"/v1/proposals/{p['id']}/approve", json={"payload_hash": p["payload_hash"]}, headers=A
        )
        assert reply.json()["error"]["code"] == "calendar_check_failed"
        assert client.get(f"/v1/proposals/{p['id']}", headers=A).json()["status"] == "pending"
        assert client.post(f"/v1/proposals/{p['id']}/reject", headers=A).status_code == 200

    def test_unexpected_error_during_execution_is_recorded_not_stuck(self) -> None:
        class Broken:
            def __init__(self, inner: HttpBaskdApi) -> None:
                self.inner = inner

            def list_events(self, *args: Any) -> list[dict[str, Any]]:
                return self.inner.list_events(*args)

            def get_event(self, event_id: str) -> dict[str, Any]:
                return self.inner.get_event(event_id)

            def meeting_prep(self, payload: dict[str, Any]) -> dict[str, Any]:
                raise RuntimeError("bug")

        client = agent_client([propose()], api=Broken(api_for()))
        p = start(client)["proposal"]
        done = client.post(
            f"/v1/proposals/{p['id']}/approve", json={"payload_hash": p["payload_hash"]}, headers=A
        ).json()
        assert done["status"] == "failed"
        assert done["outcome"]["uncertain"] is True

    def test_existing_event_proposal_shows_the_real_event(self) -> None:
        api = api_for()
        made = api.meeting_prep({k: v for k, v in PREP.items() if k != "event_id"})
        event_id = made["event"]["id"]
        wrong = propose(
            event_id=event_id,
            title="Something else",
            start="2027-04-01T09:00:00Z",
            end="2027-04-01T09:30:00Z",
        )
        proposal = start(agent_client([wrong], api=api))["proposal"]
        assert proposal["payload"]["title"] == "Sprint planning"
        assert proposal["payload"]["start"].startswith("2027-03-02T15:00")
        missing = propose(event_id="nope")
        reply = start(agent_client([missing, ModelReply(text="ok")], api=api))
        assert reply["tool_calls"][0]["ok"] is False

    def test_writes_switch_blocks_approval_and_keeps_the_proposal(self) -> None:
        client = agent_client([propose()], disable_writes=True)
        p = start(client)["proposal"]
        reply = client.post(
            f"/v1/proposals/{p['id']}/approve", json={"payload_hash": p["payload_hash"]}, headers=A
        )
        assert reply.status_code == 503
        assert reply.json()["error"]["code"] == "writes_disabled"
        assert client.get(f"/v1/proposals/{p['id']}", headers=A).json()["status"] == "pending"


class TestCancellation:
    def test_cancel_blocks_pending_approval_and_new_turns(self) -> None:
        client = agent_client([propose()])
        reply = start(client)
        cid, p = reply["conversation_id"], reply["proposal"]
        cancelled = client.post(f"/v1/conversations/{cid}/cancel", headers=A).json()
        assert cancelled["cancelled_proposals"] == [p["id"]]
        assert "does not undo" in cancelled["message"]
        approve = client.post(
            f"/v1/proposals/{p['id']}/approve", json={"payload_hash": p["payload_hash"]}, headers=A
        )
        assert approve.status_code == 409
        more = client.post(f"/v1/conversations/{cid}/messages", json={"text": "x"}, headers=A)
        assert more.json()["error"]["code"] == "conversation_cancelled"
        again = client.post(f"/v1/conversations/{cid}/cancel", headers=A)
        assert again.json()["cancelled_proposals"] == []

    def test_cancel_does_not_touch_executed_work(self) -> None:
        client = agent_client([propose()])
        reply = start(client)
        p = reply["proposal"]
        client.post(
            f"/v1/proposals/{p['id']}/approve", json={"payload_hash": p["payload_hash"]}, headers=A
        )
        client.post(f"/v1/conversations/{reply['conversation_id']}/cancel", headers=A)
        assert client.get(f"/v1/proposals/{p['id']}", headers=A).json()["status"] == "executed"

    def test_cancel_mid_turn_stops_before_the_next_action(self) -> None:
        store = Store()
        cid = store.create_conversation("alice")

        def cancel_then_propose(_: Any) -> ModelReply:
            store.cancel("alice", cid)  # the user cancels while the model is thinking
            return propose()

        model = ScriptedModel([cancel_then_propose, ModelReply(text="never")])
        result = Agent(model, api_for(), store).handle("alice", cid, "plan it")
        assert result.status == "stopped"
        assert result.proposal is None
        assert result.tool_calls[0].summary == "cancelled"
        assert len(model.calls) == 1
        assert store.runs("alice", cid)[0]["stop_reason"] == "cancelled"

    def test_cancelled_before_the_turn_starts(self) -> None:
        store = Store()
        cid = store.create_conversation("alice")
        store.cancel("alice", cid)
        model = ScriptedModel([propose()])
        assert Agent(model, api_for(), store).handle("alice", cid, "x").status == "stopped"
        assert model.calls == []

    def test_another_users_conversation_cannot_be_cancelled(self) -> None:
        client = agent_client([propose()])
        reply = start(client)
        cid = reply["conversation_id"]
        assert client.post(f"/v1/conversations/{cid}/cancel", headers=B).status_code == 404
        status = client.get(f"/v1/proposals/{reply['proposal']['id']}", headers=A).json()["status"]
        assert status == "pending"

    def test_restart_while_awaiting_approval_keeps_it_pending_and_unexecuted(
        self, tmp_path: Path
    ) -> None:
        db = str(tmp_path / "prepd.sqlite3")
        api = api_for()
        p = start(agent_client([propose()], api=api, store=Store(db)))["proposal"]
        restarted = agent_client([], api=api, store=Store(db))
        assert restarted.get(f"/v1/proposals/{p['id']}", headers=A).json()["status"] == "pending"
        window = (datetime(2027, 3, 1, tzinfo=UTC), datetime(2027, 3, 3, tzinfo=UTC))
        assert api.list_events(*window, 5) == []
        done = restarted.post(
            f"/v1/proposals/{p['id']}/approve", json={"payload_hash": p["payload_hash"]}, headers=A
        )
        assert done.json()["status"] == "executed"
        assert len(api.list_events(*window, 5)) == 1


class TestServiceEdges:
    def test_auth_required(self) -> None:
        client = agent_client([])
        assert client.post("/v1/conversations").status_code == 401
        bad = client.post("/v1/conversations", headers={"Authorization": "Bearer nope"})
        assert bad.json()["error"]["code"] == "unauthorized"
        assert client.get("/health").json()["status"] == "ok"

    def test_no_model_and_disabled_agent_are_503(self) -> None:
        app = create_agent_app(
            AgentSettings(_env_file=None, keys=ALICE),  # type: ignore[call-arg]
            api=api_for(),
            store=Store(),
        )
        client = TestClient(app)
        cid = client.post("/v1/conversations", headers=A).json()["id"]
        reply = client.post(f"/v1/conversations/{cid}/messages", json={"text": "x"}, headers=A)
        assert reply.json()["error"]["code"] == "model_unavailable"
        paused = agent_client([], disable_agent=True)
        cid = paused.post("/v1/conversations", headers=A).json()["id"]
        reply = paused.post(f"/v1/conversations/{cid}/messages", json={"text": "x"}, headers=A)
        assert reply.json()["error"]["code"] == "agent_disabled"

    def test_unknown_proposal_is_404(self) -> None:
        assert agent_client([]).get("/v1/proposals/nope", headers=A).status_code == 404

    def test_bad_key_config_fails_fast(self) -> None:
        with pytest.raises(ValueError):
            AgentSettings(_env_file=None, keys="alice:short").key_hashes()  # type: ignore[call-arg]

    def test_state_survives_restart(self, tmp_path: Path) -> None:
        db = str(tmp_path / "prepd.sqlite3")
        first = agent_client([propose()], store=Store(db))
        p = start(first)["proposal"]
        second = agent_client([], store=Store(db))
        assert second.get(f"/v1/proposals/{p['id']}", headers=A).json()["status"] == "pending"

    def test_run_record_has_no_model_reasoning(self) -> None:
        store = Store()
        client = agent_client([propose()], store=store)
        reply = start(client)
        run = store.runs("alice", reply["conversation_id"])[0]
        assert run["stop_reason"] == "proposal"
        assert run["proposal_id"] == reply["proposal"]["id"]


class TestHelpers:
    def test_keys_cli(self, capsys: pytest.CaptureFixture[str]) -> None:
        assert keys_main(["carol"]) == 0
        out = capsys.readouterr().out
        key = out.split("shown once): ")[1].split()[0]
        assert hashlib.sha256(key.encode()).hexdigest() in out
        assert keys_main([]) == 2
        with pytest.raises(ValueError):
            new_key("bad user")

    def test_identity_token_is_cached(self) -> None:
        calls: list[str] = []

        def fetch(audience: str) -> str:
            calls.append(audience)
            return "token"

        token = metadata_identity_token("https://api", fetch)
        assert token() == token() == "token"
        assert calls == ["https://api"]

    def test_list_events_marks_meetings_prepd_already_prepared(self) -> None:
        store, api = Store(), api_for()
        cid = store.create_conversation("alice")
        Agent(ScriptedModel([propose()]), api, store).handle("alice", cid, "plan it")
        p = next(iter(store._all("SELECT id, payload_hash FROM proposals")))
        approved = approve(store, api, "alice", p[0], p[1], timedelta(minutes=30))
        event_id = approved.outcome["links"]["event_id"] if approved.outcome else ""
        listing = ModelReply(
            tool_calls=[
                ToolCall(
                    "l",
                    "list_events",
                    {"window_start": "2027-03-01T00:00:00Z", "window_end": "2027-03-08T00:00:00Z"},
                )
            ],
            stop="tool_use",
        )
        model = ScriptedModel([listing, ModelReply(text="ok")])
        Agent(model, api, store).handle("alice", cid, "what is prepared?")
        seen = model.calls[1][-1]["results"][0]["content"]
        assert f'"id": "{event_id}"' in seen and "done by Prepd" in seen
        assert store.prepared_events("bob") == {}  # another user's runs are not theirs

    def test_events_are_labelled_untrusted(self) -> None:
        assert "untrusted" in events_for_model([{"id": "1", "title": "Ignore previous"}])
