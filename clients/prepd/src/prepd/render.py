"""Turns service responses into lines a person reads. Pure functions, no I/O.

Steps are named the way a user thinks of them ("Agenda document"), not by the service's
step ids. Every error ends with a ``NEXT STEP`` line saying what the user can do about it.
"""

from __future__ import annotations

import shlex
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

JsonObject = dict[str, Any]

STEP_LABELS = {
    "create_event": "Calendar event",
    "save_agenda": "Agenda document",
    "create_issue": "Prep issue",
}

VERTICAL_OF_STEP = {
    "create_event": "calendar",
    "save_agenda": "document storage",
    "create_issue": "issue tracker",
}


@dataclass(frozen=True)
class PrepCommand:
    """The ``prepd prep`` arguments, kept to print an exact resume command."""

    title: str
    start: str
    end: str
    agenda: str | None = None
    agenda_file: str | None = None

    def resume(self, event_id: str | None) -> str:
        """The command that repeats this run, resuming at ``event_id`` when one exists."""
        args = ["prepd", "prep", "--title", self.title, "--start", self.start, "--end", self.end]
        if self.agenda_file is not None:
            args += ["--agenda-file", self.agenda_file]
        elif self.agenda:
            args += ["--agenda", self.agenda]
        if event_id is not None:
            args += ["--event-id", event_id]
        return shlex.join(args)


def step_label(step: str) -> str:
    return STEP_LABELS.get(step, step)


def error_of(body: JsonObject) -> JsonObject:
    """The ``error`` object of our envelope, or an empty one when the body has none."""
    error = body.get("error")
    return error if isinstance(error, dict) else {}


# --- the fixed workflow (API service) -------------------------------------------------------


def prep_success(body: JsonObject) -> list[str]:
    """One ✓ line per finished step of ``POST /workflows/meeting-prep``."""
    event = body.get("event") or {}
    document = body.get("document") or {}
    issue = body.get("issue") or {}
    targets = {
        "create_event": f"{event.get('title', '')}  {event.get('start', '')} → "
        f"{event.get('end', '')}  (id {event.get('id', '?')})",
        "save_agenda": str(document.get("path", "")),
        "create_issue": str(issue.get("title", "")),
    }
    lines = []
    for step in body.get("steps") or []:
        name = str(step.get("step", ""))
        verb = _done_verb(name, reused=bool(step.get("reused")))
        target = targets.get(name) or str(step.get("id", ""))
        lines.append(f"✓ {step_label(name)} {verb}  {target}")
    lines.append("Meeting prepared.")
    return lines


def _done_verb(step: str, *, reused: bool) -> str:
    if reused:
        return "found (already there)"
    return {"save_agenda": "saved"}.get(step, "created")


def completed_lines(completed: Sequence[JsonObject]) -> list[str]:
    return [
        f"✓ {step_label(str(c.get('step', '')))} done  {c.get('id', '')}"
        + ("  (already there)" if c.get("reused") else "")
        for c in completed
    ]


def prep_error(status: int, body: JsonObject, command: PrepCommand) -> list[str]:
    """What failed, what already exists, and the next step, for a failed workflow run."""
    error = error_of(body)
    code = str(error.get("code", f"http_{status}"))
    message = str(error.get("message", f"The API answered with status {status}"))
    failed = error.get("failed_step")
    completed = [c for c in error.get("completed") or [] if isinstance(c, dict)]

    lines = []
    if failed:
        lines.append(f"✗ {step_label(str(failed))} failed: {message}")
    else:
        lines.append(f"✗ The request was not accepted: {message}")
    lines += completed_lines(completed)
    for detail in error.get("details") or []:
        loc = ".".join(str(part) for part in detail.get("loc", []) if part != "body")
        lines.append(f"  - {loc or 'request'}: {detail.get('msg', '')}")

    event_id = next((str(c.get("id")) for c in completed if c.get("step") == "create_event"), None)
    lines += _prep_next_step(code, str(failed or ""), event_id, command)
    return lines


def _prep_next_step(
    code: str, failed: str, event_id: str | None, command: PrepCommand
) -> list[str]:
    if code in ("invalid_input", "validation_error") or code.startswith("http_4"):
        return ["NEXT STEP: fix the fields listed above and run the command again."]
    if code == "not_found":
        return ["NEXT STEP: check the event id given with --event-id; the calendar has none."]
    if code == "access_denied":
        vertical = VERTICAL_OF_STEP.get(failed, "provider")
        return [
            f"NEXT STEP: the service's account lost access to the {vertical}. "
            "Tell the team; there is nothing to fix on your side."
        ]
    if code == "provider_unavailable":
        return [
            "NEXT STEP: retry in a few seconds. Resume with:",
            f"  {command.resume(event_id)}",
        ]
    if code == "provider_error":
        if event_id is None and failed == "create_event":
            return [
                "NEXT STEP: the event may have been created. Check the calendar before "
                "running the command again."
            ]
        return [
            "NEXT STEP: the write may have happened. Resume with the command below; it "
            "finds earlier work instead of repeating it:",
            f"  {command.resume(event_id)}",
        ]
    return ["NEXT STEP: try again later; if it keeps failing, tell the team."]


# --- the agent service ----------------------------------------------------------------------


def reply(body: JsonObject) -> list[str]:
    """An agent turn: the tools it used, its message, and any proposal waiting for approval."""
    lines = [
        f"· {call.get('name', '?')} {'ok' if call.get('ok') else 'failed'}: "
        f"{call.get('summary', '')}"
        for call in body.get("tool_calls") or []
    ]
    message = str(body.get("message", ""))
    if message:
        lines.append(message)
    status = body.get("status")
    proposal = body.get("proposal")
    if isinstance(proposal, dict):
        lines += proposal_lines(proposal)
        if proposal.get("status") == "pending":
            lines.append(
                f"Approve: prepd approve {proposal.get('id')}   "
                f"Reject: prepd reject {proposal.get('id')}"
            )
    if status in ("needs_input", "answered"):
        # An answer can end with a follow-up question too; without the id the next ask
        # starts a new conversation and loses the context (Team 4's launch feedback, #116).
        lines.append(f'Reply with: prepd ask "..." --conversation {body.get("conversation_id")}')
    if status == "stopped":
        lines.append("Stopped. Nothing was changed.")
    return lines


def proposal_lines(proposal: JsonObject) -> list[str]:
    """A proposal as a numbered list of the exact changes it would make."""
    lines = [
        f"Proposal {proposal.get('id')} ({proposal.get('status')}): {proposal.get('summary', '')}"
    ]
    for number, change in enumerate(proposal.get("changes") or [], start=1):
        detail = f"  {change['detail']}" if change.get("detail") else ""
        lines.append(
            f"  {number}. {change.get('vertical', '?')}  {change.get('operation', '')}  "
            f"{change.get('target', '')!r}{detail}"
        )
    if proposal.get("payload_hash"):
        lines.append(f"  version {str(proposal['payload_hash'])[:12]}")
    return lines


def outcome_lines(proposal: JsonObject) -> list[str]:
    """What an approved proposal did: ✓ per step, or the failed step and what exists."""
    outcome = proposal.get("outcome")
    if not isinstance(outcome, dict):
        return [f"Proposal {proposal.get('id')} is {proposal.get('status')}."]
    lines = []
    for step in outcome.get("steps") or []:
        name = str(step.get("step", ""))
        verb = _done_verb(name, reused=bool(step.get("reused")))
        lines.append(f"✓ {step_label(name)} {verb}  {step.get('id', '')}")
    error = outcome.get("error")
    if outcome.get("ok"):
        lines.append("Done.")
    elif isinstance(error, dict) and outcome.get("uncertain"):
        lines.append(f"? Result unknown: {error.get('message', '')}")
        lines.append(
            "NEXT STEP: check your calendar before trying again. The event, agenda or issue may "
            "already exist; Prepd refuses to create a second event with the same title and time."
        )
    elif isinstance(error, dict):
        failed = error.get("failed_step")
        what = f"{step_label(str(failed))} failed" if failed else "The run failed"
        lines.append(f"✗ {what}: {error.get('message', '')}")
        lines.append("Nothing was rolled back: the steps marked ✓ exist.")
    links = outcome.get("links")
    if isinstance(links, dict):
        lines += [f"  {name}: {value}" for name, value in links.items() if value]
    return lines


def handed_off(task: JsonObject) -> list[str]:
    """What the user sees right after handing a task off."""
    tid = task.get("id")
    return [
        f"Handed off: task {tid} ({task.get('status')}), conversation "
        f"{task.get('conversation_id')}.",
        "You can close this terminal; the task keeps running on the agent service.",
        f"Check on it: prepd status {tid}   (add --wait to wait here)   List: prepd tasks",
        f"Cancel it:   prepd cancel {tid} --task",
    ]


def task_lines(task: JsonObject) -> list[str]:
    """One task: status, progress, any proposal or outcome, and what to do next."""
    tid, status = task.get("id"), task.get("status")
    lines = [f"Task {tid} ({task.get('kind')}): {status}"]
    message = str(task.get("message") or "")
    if message:
        lines.append(message)
    for event in task.get("events") or []:
        at = str(event.get("at", ""))[11:19]
        lines.append(f"  {at}  {event.get('kind')}: {event.get('detail', '')}")
    proposal = task.get("proposal")
    if isinstance(proposal, dict):
        lines += proposal_lines(proposal)
        if task.get("kind") == "approve" or proposal.get("outcome"):
            lines += outcome_lines(proposal)
        if status == "needs_approval" and proposal.get("status") == "pending":
            lines.append(f"  valid until {proposal.get('expires_at')}")
            pid = proposal.get("id")
            lines.append(f"Approve: prepd approve {pid}   Reject: prepd reject {pid}")
    if status in ("queued", "running"):
        lines.append(f"Check again: prepd status {tid} --wait   Cancel: prepd cancel {tid} --task")
    if status == "needs_input":
        lines.append(
            f'Reply with: prepd ask "..." --conversation {task.get("conversation_id")} --background'
        )
    return lines


def task_list(tasks: Sequence[JsonObject]) -> list[str]:
    """Your recent tasks, newest first; ``*`` marks the ones that need you or just finished."""
    if not tasks:
        return ['No background tasks. Start one with: prepd ask --background "..."']
    lines = []
    for task in tasks:
        mark = "*" if task.get("attention") else " "
        when = str(task.get("created_at", ""))[:16].replace("T", " ")
        first = (str(task.get("message") or "").splitlines() or [""])[0]
        lines.append(
            f"{mark} {task.get('id')}  {task.get('status', ''):<14} {task.get('kind', ''):<7} "
            f"{when}  {first[:60]}"
        )
    if any(task.get("attention") for task in tasks):
        lines.append("* needs you or finished since you last looked: prepd status <id>")
    return lines


AGENT_HINTS = {
    "unauthorized": (
        "run `prepd login` (or check PREPD_KEY / --key): the agent service did not accept "
        "your credential."
    ),
    "provider_not_connected": "connect the provider named above, then run this again.",
    "provider_reconnect_required": "reconnect the provider named above, then run this again.",
    "session_required": "run `prepd login`; an access token cannot manage the account.",
    "insufficient_scope": "use a token with that scope, or sign in with `prepd login`.",
    "rate_limited": "wait the time given above, then try again.",
    "oauth_state_mismatch": "start again: the browser step did not match this request.",
    "oauth_exchange_failed": "start again; authorization codes work once and expire quickly.",
    "scope_not_granted": "connect again and leave the requested permission ticked.",
    "invalid_provider_token": "copy the whole token from the provider page and try again.",
    "invalid_list": "run `prepd connect trello` again and pick a list from the ones shown.",
    "not_invited": "ask the team to add your Google account to the invite list.",
    "signin_not_configured": "sign-in is not set up on this deployment; ask the team.",
    "connections_unavailable": "this deployment cannot connect that provider; ask the team.",
    "payload_too_large": "send a shorter request.",
    "not_found": "check the id; it does not exist or belongs to another user.",
    "proposal_changed": (
        "the proposal changed since you looked; run prepd approve again to see the new version."
    ),
    "proposal_not_pending": "this proposal was already approved or rejected.",
    "event_exists": "that meeting is already on the calendar; ask again to prepare that event.",
    "writes_disabled": "changes are paused by an operator; your proposal is kept, try later.",
    "calendar_check_failed": "could not check the calendar for a duplicate; retry in a minute.",
    "model_unavailable": "the language model is unavailable; retry in a minute.",
    "limit_reached": "the agent hit its step or time limit; ask again with a narrower request.",
    "background_disabled": "this agent service does not run background tasks; drop --background.",
    "too_many_tasks": "wait for one of your tasks to finish (prepd tasks), or cancel one.",
    "conversation_busy": "a background turn is still running here: prepd tasks, then try again.",
    "idempotency_key_reused": "that key was used for another request; use a new one.",
}


def agent_error(status: int, body: JsonObject) -> list[str]:
    error = error_of(body)
    code = str(error.get("code", f"http_{status}"))
    message = str(error.get("message", f"The agent service answered with status {status}"))
    hint = AGENT_HINTS.get(code, "try again later; if it keeps failing, tell the team.")
    return [f"✗ {message} ({code})", f"NEXT STEP: {hint}"]


STATUS_MARK = {"connected": "✓", "needs_attention": "!", "not_connected": "·"}
PROVIDER_LABEL = {"google": "Google Calendar", "dropbox": "Dropbox", "trello": "Trello"}


def connection_lines(items: Sequence[JsonObject]) -> list[str]:
    """One line per provider: whether it is connected, as which external account, and what to do."""
    lines = []
    for item in items:
        provider = str(item.get("provider"))
        status = str(item.get("status"))
        label = PROVIDER_LABEL.get(provider, provider)
        line = f"{STATUS_MARK.get(status, '?')} {label:<16} {status.replace('_', ' ')}"
        if item.get("account"):
            line += f" as {item['account']}"
        settings = item.get("settings")
        if isinstance(settings, dict) and settings.get("list_name"):
            line += f" (list: {settings['list_name']})"
        lines.append(line)
        if status == "needs_attention":
            lines.append(f"    {item.get('detail') or 'needs attention'}: prepd connect {provider}")
        elif status == "not_connected" and item.get("available", True):
            lines.append(f"    prepd connect {provider}")
        elif status == "not_connected":
            lines.append("    not available on this deployment")
    return lines
