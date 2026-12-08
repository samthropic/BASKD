"""The ``prepd`` CLI against a fake transport: what it sends and what the user sees."""

from __future__ import annotations

import io
import json
import runpy
import urllib.error
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from prepd import render, transport
from prepd.auth import FileCredentials
from prepd.cli import main

API = "http://api.test"
AGENT = "http://agent.test"
ENV = {"PREPD_API_URL": API, "PREPD_AGENT_URL": AGENT, "PREPD_KEY": "k-123"}

PREP_ARGS = [
    "prep",
    "--title",
    "Sync with Team 5",
    "--start",
    "2026-12-08T15:00:00-05:00",
    "--end",
    "2026-12-08T15:30:00-05:00",
    "--agenda",
    "- contract mismatches",
]

PREP_OK = {
    "event": {
        "id": "evt1",
        "title": "Sync with Team 5",
        "start": "2026-12-08T20:00:00Z",
        "end": "2026-12-08T20:30:00Z",
    },
    "document": {"path": "/baskd/meeting-prep/evt1.md", "id": "id:1"},
    "issue": {"id": "card1", "title": "Prep: Sync with Team 5 [evt:evt1]"},
    "steps": [
        {"step": "create_event", "id": "evt1", "reused": False},
        {"step": "save_agenda", "id": "/baskd/meeting-prep/evt1.md", "reused": True},
        {"step": "create_issue", "id": "card1", "reused": False},
    ],
}

PROPOSAL = {
    "id": "p1",
    "status": "pending",
    "summary": "Schedule and prep the Team 5 sync",
    "changes": [
        {
            "vertical": "calendar",
            "operation": "create event",
            "target": "Sync with Team 5",
            "detail": "Tue Dec 8 20:00-20:30 UTC",
        },
        {"vertical": "storage", "operation": "save agenda", "target": "/baskd/...", "detail": ""},
        {"vertical": "issues", "operation": "create issue", "target": "Prep: ...", "detail": ""},
    ],
    "payload_hash": "abc123def4567890",
    "outcome": None,
}


@dataclass
class Sent:
    method: str
    url: str
    headers: dict[str, str]
    body: dict[str, Any] | None


@dataclass
class FakeTransport:
    """Answers each request with the next canned (status, body) and records what was sent."""

    responses: list[tuple[int, dict[str, Any]]]
    sent: list[Sent] = field(default_factory=list)

    def send(
        self, method: str, url: str, headers: dict[str, str], body: dict[str, Any] | None
    ) -> tuple[int, dict[str, Any]]:
        self.sent.append(Sent(method, url, headers, body))
        return self.responses.pop(0)


class Unreachable:
    def send(
        self, method: str, url: str, headers: dict[str, str], body: dict[str, Any] | None
    ) -> tuple[int, dict[str, Any]]:
        raise transport.ConnectionFailed(url, "connection refused")


def run(
    args: list[str],
    fake: Any,
    *,
    env: dict[str, str] | None = None,
    stdin: str = "",
) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    code = main(
        args,
        transport=fake,
        env=ENV if env is None else env,
        stdin=io.StringIO(stdin),
        stdout=out,
        stderr=err,
        credentials=FileCredentials(Path("/nonexistent/prepd/credentials.json")),
    )
    return code, out.getvalue(), err.getvalue()


def workflow_error(
    code: str, failed: str | None, completed: list[dict[str, Any]]
) -> dict[str, Any]:
    error: dict[str, Any] = {"code": code, "message": "It broke", "retryable": False}
    if failed:
        error["failed_step"] = failed
        error["completed"] = completed
    return {"error": error}


EVENT_DONE = [{"step": "create_event", "id": "evt1", "reused": False}]


class TestPrep:
    def test_sends_the_workflow_request_and_shows_each_step(self) -> None:
        fake = FakeTransport([(201, PREP_OK)])
        code, out, _ = run(PREP_ARGS, fake)

        assert code == 0
        [sent] = fake.sent
        assert (sent.method, sent.url) == ("POST", f"{API}/workflows/meeting-prep")
        assert sent.body == {
            "title": "Sync with Team 5",
            "start": "2026-12-08T15:00:00-05:00",
            "end": "2026-12-08T15:30:00-05:00",
            "agenda": "- contract mismatches",
        }
        assert "Authorization" not in sent.headers
        assert "✓ Calendar event created  Sync with Team 5" in out
        assert "✓ Agenda document found (already there)  /baskd/meeting-prep/evt1.md" in out
        assert "✓ Prep issue created  Prep: Sync with Team 5 [evt:evt1]" in out

    def test_event_id_agenda_file_and_api_token(self, tmp_path: Path) -> None:
        agenda = tmp_path / "agenda.md"
        agenda.write_text("1. Releases\n", encoding="utf-8")
        fake = FakeTransport([(201, PREP_OK)])
        args = [*PREP_ARGS[:7], "--agenda-file", str(agenda), "--event-id", "evt1"]
        code, _, _ = run(args, fake, env={**ENV, "PREPD_API_TOKEN": "tok"})

        assert code == 0
        assert fake.sent[0].body is not None
        assert fake.sent[0].body["agenda"] == "1. Releases\n"
        assert fake.sent[0].body["event_id"] == "evt1"
        assert fake.sent[0].headers["Authorization"] == "Bearer tok"

    def test_unreadable_agenda_file_is_a_usage_error(self, tmp_path: Path) -> None:
        args = [*PREP_ARGS[:7], "--agenda-file", str(tmp_path / "missing.md")]
        code, _, err = run(args, FakeTransport([]))
        assert code == 2
        assert "cannot read --agenda-file" in err

    def test_flags_override_the_environment(self) -> None:
        fake = FakeTransport([(201, PREP_OK)])
        run([*PREP_ARGS, "--api-url", "http://other.test/"], fake)
        assert fake.sent[0].url == "http://other.test/workflows/meeting-prep"

    def test_default_url_without_environment(self) -> None:
        fake = FakeTransport([(201, PREP_OK)])
        run(PREP_ARGS, fake, env={})
        assert fake.sent[0].url == "http://localhost:8000/workflows/meeting-prep"

    def test_validation_error_lists_the_fields(self) -> None:
        body = {
            "error": {
                "code": "invalid_input",
                "message": "The request is invalid",
                "retryable": False,
                "details": [{"loc": ["body", "end"], "msg": "must be after start", "type": "x"}],
            }
        }
        code, out, _ = run(PREP_ARGS, FakeTransport([(422, body)]))
        assert code == 1
        assert "✗ The request was not accepted: The request is invalid" in out
        assert "  - end: must be after start" in out
        assert "NEXT STEP: fix the fields listed above" in out

    def test_not_found_points_at_the_event_id(self) -> None:
        _, out, _ = run(PREP_ARGS, FakeTransport([(404, workflow_error("not_found", None, []))]))
        assert "NEXT STEP: check the event id" in out

    def test_access_denied_names_the_vertical(self) -> None:
        body = workflow_error("access_denied", "save_agenda", EVENT_DONE)
        _, out, _ = run(PREP_ARGS, FakeTransport([(403, body)]))
        assert "✗ Agenda document failed: It broke" in out
        assert "✓ Calendar event done  evt1" in out
        assert "lost access to the document storage" in out

    def test_unavailable_prints_the_exact_resume_command(self) -> None:
        body = workflow_error("provider_unavailable", "create_issue", EVENT_DONE)
        _, out, _ = run(PREP_ARGS, FakeTransport([(503, body)]))
        assert "NEXT STEP: retry in a few seconds. Resume with:" in out
        assert (
            "  prepd prep --title 'Sync with Team 5' --start 2026-12-08T15:00:00-05:00 "
            "--end 2026-12-08T15:30:00-05:00 --agenda '- contract mismatches' --event-id evt1"
        ) in out

    def test_provider_error_resumes_with_the_event_id(self) -> None:
        body = workflow_error("provider_error", "create_issue", EVENT_DONE)
        _, out, _ = run(PREP_ARGS, FakeTransport([(502, body)]))
        assert "the write may have happened" in out
        assert "--event-id evt1" in out

    def test_provider_error_on_the_event_says_to_check_the_calendar(self) -> None:
        body = workflow_error("provider_error", "create_event", [])
        _, out, _ = run(PREP_ARGS, FakeTransport([(502, body)]))
        assert "the event may have been created" in out

    def test_unknown_error_without_envelope(self) -> None:
        code, out, _ = run(PREP_ARGS, FakeTransport([(500, {})]))
        assert code == 1
        assert "status 500" in out
        assert "NEXT STEP: try again later" in out

    def test_unreachable_service_exits_3(self) -> None:
        code, _, err = run(PREP_ARGS, Unreachable())
        assert code == 3
        assert f"cannot reach {API}/workflows/meeting-prep: is the service running?" in err


def reply(status: str, **extra: Any) -> dict[str, Any]:
    return {
        "conversation_id": "c1",
        "status": status,
        "message": "Here you go.",
        "proposal": None,
        "tool_calls": [{"name": "list_events", "ok": True, "summary": "3 events"}],
        **extra,
    }


class TestAsk:
    def test_creates_a_conversation_then_sends_the_message(self) -> None:
        fake = FakeTransport([(201, {"id": "c1"}), (200, reply("answered"))])
        code, out, _ = run(["ask", "What is on this week?"], fake)

        assert code == 0
        create, message = fake.sent
        assert (create.method, create.url) == ("POST", f"{AGENT}/v1/conversations")
        assert create.headers["Authorization"] == "Bearer k-123"
        assert message.url == f"{AGENT}/v1/conversations/c1/messages"
        assert message.body == {"text": "What is on this week?"}
        assert "conversation: c1" in out
        assert "· list_events ok: 3 events" in out
        assert "Here you go." in out

    def test_continues_a_conversation(self) -> None:
        fake = FakeTransport([(200, reply("needs_input"))])
        _, out, _ = run(["ask", "Tuesday", "--conversation", "c1", "--key", "flag"], fake)
        [sent] = fake.sent
        assert sent.url == f"{AGENT}/v1/conversations/c1/messages"
        assert sent.headers["Authorization"] == "Bearer flag"
        assert 'Reply with: prepd ask "..." --conversation c1' in out

    def test_shows_a_proposal_and_how_to_approve_it(self) -> None:
        fake = FakeTransport([(200, reply("needs_approval", proposal=PROPOSAL))])
        _, out, _ = run(["ask", "prep it", "--conversation", "c1"], fake)
        assert "Proposal p1 (pending): Schedule and prep the Team 5 sync" in out
        assert "  1. calendar  create event  'Sync with Team 5'  Tue Dec 8 20:00-20:30 UTC" in out
        assert "  3. issues  create issue  'Prep: ...'" in out
        assert "Approve: prepd approve p1   Reject: prepd reject p1" in out

    def test_an_answer_says_how_to_follow_up(self) -> None:
        # An answer may end by offering more; the id keeps that context (#116).
        fake = FakeTransport([(200, reply("answered"))])
        _, out, _ = run(["ask", "What is on tomorrow?", "--conversation", "c1"], fake)
        assert 'Reply with: prepd ask "..." --conversation c1' in out

    def test_ctrl_c_stops_without_a_traceback(self) -> None:
        class Interrupted:
            def send(self, *_: Any) -> tuple[int, dict[str, Any]]:
                raise KeyboardInterrupt

        code, out, err = run(["ask", "hi", "--conversation", "c1"], Interrupted())
        assert code == 130
        assert err.strip() == "prepd: stopped."
        assert "Traceback" not in out + err

    def test_stopped_says_nothing_changed(self) -> None:
        fake = FakeTransport([(200, reply("stopped", tool_calls=[], message=""))])
        _, out, _ = run(["ask", "x", "--conversation", "c1"], fake)
        assert "Stopped. Nothing was changed." in out

    def test_missing_key_is_a_usage_error(self) -> None:
        code, _, err = run(["ask", "hi"], FakeTransport([]), env={})
        assert code == 2
        assert "prepd login" in err and "PREPD_KEY" in err

    def test_conversation_create_error(self) -> None:
        body = {"error": {"code": "unauthorized", "message": "Bad key", "retryable": False}}
        code, out, _ = run(["ask", "hi"], FakeTransport([(401, body)]))
        assert code == 1
        assert "✗ Bad key (unauthorized)" in out
        assert "check PREPD_KEY" in out

    def test_message_error(self) -> None:
        body = {"error": {"code": "model_unavailable", "message": "Down", "retryable": True}}
        code, out, _ = run(["ask", "hi", "--conversation", "c1"], FakeTransport([(503, body)]))
        assert code == 1
        assert "retry in a minute" in out


EXECUTED = {
    **PROPOSAL,
    "status": "executed",
    "outcome": {
        "ok": True,
        "steps": PREP_OK["steps"],
        "error": None,
        "links": {"event_id": "evt1", "document_path": "/baskd/meeting-prep/evt1.md"},
    },
}


class TestApprove:
    def test_shows_the_changes_then_approves_the_hash_it_showed(self) -> None:
        fake = FakeTransport([(200, PROPOSAL), (200, EXECUTED)])
        code, out, _ = run(["approve", "p1"], fake, stdin="y\n")

        assert code == 0
        get, post = fake.sent
        assert (get.method, get.url) == ("GET", f"{AGENT}/v1/proposals/p1")
        assert (post.method, post.url) == ("POST", f"{AGENT}/v1/proposals/p1/approve")
        assert post.body == {"payload_hash": "abc123def4567890"}
        assert "Apply these 3 changes? [y/N]" in out
        assert "✓ Calendar event created  evt1" in out
        assert "Done." in out
        assert "  event_id: evt1" in out

    def test_answering_no_sends_nothing(self) -> None:
        fake = FakeTransport([(200, PROPOSAL)])
        code, out, _ = run(["approve", "p1"], fake, stdin="n\n")
        assert code == 0
        assert len(fake.sent) == 1
        assert "Not approved. Nothing was changed." in out

    def test_yes_skips_the_question(self) -> None:
        fake = FakeTransport([(200, PROPOSAL), (200, EXECUTED)])
        _, out, _ = run(["approve", "p1", "--yes"], fake)
        assert "[y/N]" not in out
        assert len(fake.sent) == 2

    def test_a_failed_step_is_reported_with_what_exists(self) -> None:
        failed = {
            **PROPOSAL,
            "status": "failed",
            "outcome": {
                "ok": False,
                "steps": EVENT_DONE,
                "error": {
                    "code": "provider_unavailable",
                    "message": "Storage is down",
                    "failed_step": "save_agenda",
                },
                "links": {"event_id": "evt1"},
            },
        }
        code, out, _ = run(
            ["approve", "p1", "--yes"], FakeTransport([(200, PROPOSAL), (200, failed)])
        )
        assert code == 1
        assert "✗ Agenda document failed: Storage is down" in out
        assert "Nothing was rolled back" in out

    def test_not_pending_is_not_approved(self) -> None:
        fake = FakeTransport([(200, EXECUTED)])
        code, out, _ = run(["approve", "p1", "--yes"], fake)
        assert code == 1
        assert "there is nothing to approve" in out
        assert len(fake.sent) == 1

    def test_unknown_proposal(self) -> None:
        body = {"error": {"code": "not_found", "message": "No such proposal", "retryable": False}}
        code, out, _ = run(["approve", "nope"], FakeTransport([(404, body)]))
        assert code == 1
        assert "belongs to another user" in out

    def test_changed_proposal_is_rejected_by_the_service(self) -> None:
        body = {"error": {"code": "proposal_changed", "message": "Changed", "retryable": False}}
        code, out, _ = run(
            ["approve", "p1", "--yes"], FakeTransport([(200, PROPOSAL), (409, body)])
        )
        assert code == 1
        assert "run prepd approve again" in out


class TestReject:
    def test_rejects(self) -> None:
        fake = FakeTransport([(200, {**PROPOSAL, "status": "rejected"})])
        code, out, _ = run(["reject", "p1"], fake)
        assert code == 0
        assert fake.sent[0].url == f"{AGENT}/v1/proposals/p1/reject"
        assert "Rejected. Nothing was changed." in out

    def test_reject_error(self) -> None:
        body = {"error": {"code": "proposal_not_pending", "message": "Done", "retryable": False}}
        code, out, _ = run(["reject", "p1"], FakeTransport([(409, body)]))
        assert code == 1
        assert "already approved or rejected" in out


def test_uncertain_outcome_tells_the_user_to_check_first() -> None:
    from prepd.render import outcome_lines

    proposal = {
        "outcome": {
            "ok": False,
            "uncertain": True,
            "steps": [],
            "error": {"code": "api_timeout", "message": "no answer", "failed_step": None},
            "links": {},
        }
    }
    text = "\n".join(outcome_lines(proposal))
    assert "Result unknown" in text and "check your calendar" in text
    assert "None" not in text
    proposal["outcome"]["uncertain"] = False
    assert "The run failed" in "\n".join(outcome_lines(proposal))


class TestCancel:
    def test_cancels(self) -> None:
        body = {"conversation_id": "c1", "cancelled_proposals": ["p1"], "message": "Cancelled."}
        fake = FakeTransport([(200, body)])
        code, out, _ = run(["cancel", "c1"], fake)
        assert code == 0
        assert fake.sent[0].url == f"{AGENT}/v1/conversations/c1/cancel"
        assert "proposal p1 cancelled" in out

    def test_cancel_error(self) -> None:
        body = {"error": {"code": "not_found", "message": "No such conversation"}}
        code, _, _ = run(["cancel", "nope"], FakeTransport([(404, body)]))
        assert code == 1


def test_version(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exit_info:
        main(["--version"])
    assert exit_info.value.code == 0
    assert capsys.readouterr().out.startswith("prepd ")


def test_usage_error_exits_2() -> None:
    with pytest.raises(SystemExit) as exit_info:
        main(["prep", "--title", "x"])
    assert exit_info.value.code == 2


def test_python_dash_m(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr("sys.argv", ["prepd", "--version"])
    with pytest.raises(SystemExit) as exit_info:
        runpy.run_module("prepd", run_name="__main__")
    assert exit_info.value.code == 0
    assert capsys.readouterr().out.startswith("prepd ")


def test_outcome_without_details() -> None:
    assert render.outcome_lines({"id": "p1", "status": "rejected"}) == ["Proposal p1 is rejected."]


class TestUrllibTransport:
    def test_success_returns_status_and_json(self, monkeypatch: pytest.MonkeyPatch) -> None:
        seen: dict[str, Any] = {}

        class Response(io.BytesIO):
            status = 201

            def __enter__(self) -> Response:
                return self

            def __exit__(self, *_: object) -> None:
                return None

        def fake_urlopen(request: Any, timeout: float) -> Response:
            seen["method"] = request.get_method()
            seen["auth"] = request.get_header("Authorization")
            seen["body"] = json.loads(request.data)
            return Response(b'{"id": "c1"}')

        monkeypatch.setattr(transport.urllib.request, "urlopen", fake_urlopen)
        status, body = transport.UrllibTransport().send(
            "POST", "http://x.test", {"Authorization": "Bearer k"}, {"a": 1}
        )
        assert (status, body) == (201, {"id": "c1"})
        assert seen == {"method": "POST", "auth": "Bearer k", "body": {"a": 1}}

    def test_http_error_returns_its_json_body(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def fake_urlopen(request: Any, timeout: float) -> Any:
            raise urllib.error.HTTPError(
                "http://x.test",
                404,
                "Not Found",
                {},
                io.BytesIO(b'{"error": {"code": "x"}}'),  # type: ignore[arg-type]
            )

        monkeypatch.setattr(transport.urllib.request, "urlopen", fake_urlopen)
        status, body = transport.UrllibTransport().send("GET", "http://x.test", {}, None)
        assert (status, body) == (404, {"error": {"code": "x"}})

    def test_non_json_body_becomes_empty(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def fake_urlopen(request: Any, timeout: float) -> Any:
            raise urllib.error.HTTPError(
                "http://x.test",
                502,
                "Bad Gateway",
                {},
                io.BytesIO(b"<html>"),  # type: ignore[arg-type]
            )

        monkeypatch.setattr(transport.urllib.request, "urlopen", fake_urlopen)
        assert transport.UrllibTransport().send("GET", "http://x.test", {}, None) == (502, {})

    def test_connection_failure(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def fake_urlopen(request: Any, timeout: float) -> Any:
            raise urllib.error.URLError("refused")

        monkeypatch.setattr(transport.urllib.request, "urlopen", fake_urlopen)
        with pytest.raises(transport.ConnectionFailed, match="is the service running"):
            transport.UrllibTransport().send("GET", "http://x.test", {}, None)


TASK = {
    "id": "t1",
    "kind": "turn",
    "conversation_id": "c1",
    "status": "queued",
    "attention": False,
    "message": "Waiting for a worker.",
    "events": [{"at": "2026-12-02T20:00:01.000000+00:00", "kind": "queued", "detail": "queued"}],
    "proposal": None,
    "created_at": "2026-12-02T20:00:01Z",
}


def waiting_for_approval() -> dict[str, Any]:
    proposal = PROPOSAL | {"conversation_id": "c1", "expires_at": "2026-12-02T20:30:00+00:00"}
    return TASK | {
        "status": "needs_approval",
        "attention": True,
        "message": "I propose a meeting.",
        "proposal": proposal,
    }


class TestBackground:
    def test_ask_background_hands_off_and_says_how_to_come_back(self) -> None:
        fake = FakeTransport([(202, TASK)])
        code, out, _ = run(["ask", "--background", "plan the sync", "--conversation", "c1"], fake)
        assert code == 0
        [sent] = fake.sent
        assert (sent.method, sent.url) == ("POST", f"{AGENT}/v1/tasks")
        assert sent.body == {"text": "plan the sync", "conversation_id": "c1"}
        assert "You can close this terminal" in out
        assert "prepd status t1" in out and "prepd cancel t1 --task" in out

    def test_ask_background_error(self) -> None:
        refused = {"error": {"code": "too_many_tasks", "message": "Too many", "retryable": True}}
        code, out, _ = run(["ask", "--background", "x"], FakeTransport([(429, refused)]))
        assert code == 1
        assert "cancel one" in out

    def test_approve_background_sends_the_hash_it_showed(self) -> None:
        fake = FakeTransport([(200, PROPOSAL), (202, TASK | {"kind": "approve"})])
        code, out, _ = run(["approve", "p1", "--yes", "--background"], fake)
        assert code == 0
        assert fake.sent[1].body == {
            "approve": {"proposal_id": "p1", "payload_hash": "abc123def4567890"}
        }
        assert "Handed off" in out

    def test_tasks_lists_and_marks_what_needs_you(self) -> None:
        listing = {"tasks": [waiting_for_approval(), TASK | {"id": "t2"}]}
        code, out, _ = run(["tasks"], FakeTransport([(200, listing)]))
        assert code == 0
        lines = out.splitlines()
        assert lines[0].startswith("* t1  needs_approval")
        assert lines[1].startswith("  t2  queued")
        assert "needs you or finished" in lines[-1]

    def test_tasks_empty_and_error(self) -> None:
        assert "No background tasks" in run(["tasks"], FakeTransport([(200, {"tasks": []})]))[1]
        failed = run(["tasks"], FakeTransport([(401, {})]))
        assert failed[0] == 1

    def test_status_shows_the_proposal_and_how_to_approve(self) -> None:
        code, out, _ = run(["status", "t1"], FakeTransport([(200, waiting_for_approval())]))
        assert code == 0
        assert "Task t1 (turn): needs_approval" in out
        assert "20:00:01  queued: queued" in out
        assert "valid until 2026-12-02T20:30:00+00:00" in out
        assert "prepd approve p1" in out

    def test_status_wait_polls_until_it_settles(self) -> None:
        naps: list[float] = []
        fake = FakeTransport(
            [(200, TASK), (200, TASK | {"status": "running"}), (200, waiting_for_approval())]
        )
        out = io.StringIO()
        code = main(
            ["status", "t1", "--wait", "--interval", "0.5"],
            transport=fake,
            env=ENV,
            stdout=out,
            stderr=io.StringIO(),
            sleep=naps.append,
        )
        assert code == 0
        assert naps == [0.5, 0.5]
        assert "needs_approval" in out.getvalue()

    def test_status_wait_gives_up_but_the_task_keeps_running(self) -> None:
        fake = FakeTransport([(200, TASK), (200, TASK)])
        out = io.StringIO()
        main(
            ["status", "t1", "--wait", "--interval", "1", "--timeout", "1"],
            transport=fake,
            env=ENV,
            stdout=out,
            stderr=io.StringIO(),
            sleep=lambda _: None,
        )
        assert "Still queued after 1 s; it keeps running." in out.getvalue()
        assert "prepd status t1 --wait" in out.getvalue()

    def test_status_of_a_failed_task_and_errors(self) -> None:
        failed = TASK | {"status": "failed", "message": "The run stopped."}
        assert run(["status", "t1"], FakeTransport([(200, failed)]))[0] == 1
        missing = {"error": {"code": "not_found", "message": "No such task", "retryable": False}}
        code, out, _ = run(["status", "nope"], FakeTransport([(404, missing)]))
        assert code == 1 and "belongs to another user" in out

    def test_status_of_an_approval_shows_its_outcome_and_needs_input_shows_the_reply(
        self,
    ) -> None:
        outcome = {"ok": True, "steps": [{"step": "create_event", "id": "evt1"}], "links": {}}
        done = TASK | {
            "kind": "approve",
            "status": "done",
            "proposal": PROPOSAL | {"status": "executed", "outcome": outcome},
        }
        assert "Done." in run(["status", "t1"], FakeTransport([(200, done)]))[1]
        asking = TASK | {"status": "needs_input", "message": "Which Tuesday?"}
        out = run(["status", "t1"], FakeTransport([(200, asking)]))[1]
        assert 'prepd ask "..." --conversation c1 --background' in out

    def test_cancel_a_task(self) -> None:
        cancelled = TASK | {"status": "cancelled", "message": "Cancelled before it ran."}
        fake = FakeTransport([(200, cancelled)])
        code, out, _ = run(["cancel", "t1", "--task"], fake)
        assert code == 0
        assert fake.sent[0].url == f"{AGENT}/v1/tasks/t1/cancel"
        assert "Cancelled before it ran." in out
        assert run(["cancel", "t1", "--task"], FakeTransport([(404, {})]))[0] == 1
