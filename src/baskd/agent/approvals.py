"""The execution boundary: a proposal runs only with its owner's approval of that exact version.

Checks, in order, on every approval (including a repeated one):

1. The proposal exists **and belongs to the caller**. Another user's id is reported as missing.
2. It is still ``pending`` and not older than the time-to-live.
3. The caller quotes the hash of the payload they were shown. A different hash means the
   proposal is not the one they saw.
4. A compare-and-set moves it to ``executing``. Only one approval can win that.

Then the stored payload goes to the API service's ``POST /workflows/meeting-prep``, the only
write path. The model is not involved here at all.
"""

from __future__ import annotations

import hmac
from datetime import UTC, datetime, timedelta
from typing import Any

from baskd.agent.api_client import ApiError, BaskdApi
from baskd.agent.store import Proposal, Store


class ApprovalError(Exception):
    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


def not_found() -> ApprovalError:
    return ApprovalError(404, "not_found", "No such proposal")


def approve(
    store: Store,
    api: BaskdApi,
    user_id: str,
    proposal_id: str,
    quoted_hash: str,
    ttl: timedelta,
    now: datetime | None = None,
) -> Proposal:
    proposal = store.proposal(user_id, proposal_id)
    if proposal is None:
        raise not_found()
    if proposal.status != "pending":
        raise ApprovalError(
            409, "proposal_not_pending", f"This proposal is {proposal.status}, not pending"
        )
    if (now or datetime.now(UTC)) - proposal.created_at > ttl:
        store.transition(user_id, proposal_id, "pending", "expired")
        raise ApprovalError(409, "proposal_not_pending", "This proposal expired; ask again")
    if not hmac.compare_digest(proposal.payload_hash, quoted_hash):
        raise ApprovalError(
            409, "proposal_changed", "The approval does not match this proposal's current version"
        )
    if not proposal.payload.get("event_id"):
        _refuse_duplicate(store, api, proposal)
    if not store.transition(user_id, proposal_id, "pending", "executing"):
        raise ApprovalError(409, "proposal_not_pending", "This proposal was already handled")

    try:
        result = api.meeting_prep(proposal.payload)
    except ApiError as error:
        outcome = _failed(error)
        status = "failed"
    except Exception as error:  # never leave the proposal stuck in "executing"
        outcome = _failed(
            ApiError(500, "agent_error", f"Unexpected {type(error).__name__}", reached=False)
        )
        status = "failed"
    else:
        outcome = _succeeded(result)
        status = "executed"
    store.finish(user_id, proposal_id, status, outcome)
    store.append(proposal.conversation_id, [{"role": "user", "text": _note(proposal, outcome)}])
    done = store.proposal(user_id, proposal_id)
    assert done is not None
    return done


def _refuse_duplicate(store: Store, api: BaskdApi, proposal: Proposal) -> None:
    """Reconcile before creating: refuse if this exact meeting is already on the calendar.

    This is what makes a retry after an uncertain (timed-out) run safe: the first attempt may
    have created the event even though no answer came back.
    """
    payload = proposal.payload
    try:
        event = find_existing_event(api, payload)
    except ApiError as error:
        raise ApprovalError(
            503,
            "calendar_check_failed",
            "Could not check the calendar for an existing copy of this meeting; nothing was "
            "changed. Try again in a minute.",
        ) from error
    if event is not None:
        store.append(
            proposal.conversation_id,
            [
                {
                    "role": "user",
                    "text": (
                        f"[app] Approval of proposal {proposal.id} was refused: the calendar "
                        f"already has '{payload['title']}' at that time (event "
                        f"{event.get('id')}). Nothing was created. To prepare it, propose "
                        f"again with event_id={event.get('id')}."
                    ),
                }
            ],
        )
        raise ApprovalError(
            409,
            "event_exists",
            f"'{payload['title']}' is already on the calendar at that time (event "
            f"{event.get('id')}); nothing was created. Ask again to prepare that event.",
        )


def find_existing_event(api: BaskdApi, payload: dict[str, Any]) -> dict[str, Any] | None:
    """The calendar event with exactly this payload's title, start and end, if there is one.

    Raises :class:`ApiError` when the calendar cannot be read; then nothing is known.
    """
    start = datetime.fromisoformat(payload["start"])
    end = datetime.fromisoformat(payload["end"])
    for event in api.list_events(start, end, 50):
        same_title = str(event.get("title", "")).strip() == payload["title"].strip()
        same_time = (
            datetime.fromisoformat(str(event.get("start"))) == start
            and datetime.fromisoformat(str(event.get("end"))) == end
        )
        if same_title and same_time:
            return event
    return None


def reject(store: Store, user_id: str, proposal_id: str) -> Proposal:
    proposal = store.proposal(user_id, proposal_id)
    if proposal is None:
        raise not_found()
    if not store.transition(user_id, proposal_id, "pending", "rejected"):
        raise ApprovalError(
            409, "proposal_not_pending", f"This proposal is {proposal.status}, not pending"
        )
    store.append(
        proposal.conversation_id,
        [{"role": "user", "text": f"[app] The user rejected proposal {proposal_id}."}],
    )
    done = store.proposal(user_id, proposal_id)
    assert done is not None
    return done


def _succeeded(result: dict[str, Any]) -> dict[str, Any]:
    return {
        "ok": True,
        "steps": result.get("steps", []),
        "error": None,
        "links": {
            "event_id": result.get("event", {}).get("id"),
            "document_path": result.get("document", {}).get("path"),
            "issue_id": result.get("issue", {}).get("id"),
        },
    }


def _failed(error: ApiError) -> dict[str, Any]:
    links = {}
    for step in error.completed:
        if step.get("step") == "create_event":
            links["event_id"] = step.get("id")
    return {
        "ok": False,
        "steps": error.completed,
        "uncertain": not error.reached or error.code == "provider_error",
        "error": {
            "code": error.code,
            "message": error.message,
            "failed_step": error.failed_step,
            "retryable": error.retryable,
        },
        "links": links,
    }


def _note(proposal: Proposal, outcome: dict[str, Any]) -> str:
    """What the model is told happened, so a follow-up ("retry") can resume correctly."""
    if outcome["ok"]:
        links = outcome["links"]
        return (
            f"[app] Proposal {proposal.id} was approved and executed: event {links['event_id']}, "
            f"agenda {links['document_path']}, issue {links['issue_id']}."
        )
    error = outcome["error"]
    event_id = outcome["links"].get("event_id")
    if outcome.get("uncertain"):
        known = f" Event {event_id} exists." if event_id else ""
        return (
            f"[app] Proposal {proposal.id} was approved, but the result is unknown "
            f"({error['code']}): the API did not confirm what happened, so the event, agenda or "
            f"issue may or may not exist.{known} Tell the user to check their calendar before "
            "trying again. Do not claim it worked or failed. If they ask to retry, propose "
            "again; approval refuses a second event with the same title and time."
        )
    resume = f" To retry, propose again with event_id={event_id}." if event_id else ""
    return (
        f"[app] Proposal {proposal.id} was approved but step {error['failed_step']} failed "
        f"({error['code']}). Completed steps were kept, nothing was rolled back.{resume}"
    )
