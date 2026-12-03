"""HTTP routes for background runs (``/v1/tasks``), added to the agent app by one call.

Routes (all authenticate like the rest of the app: a session, a personal access token or an
operator key, Level 4.1)::

    POST /v1/tasks {text, conversation_id?}                -> 202 Task (a turn)
    POST /v1/tasks {approve: {proposal_id, payload_hash}}  -> 202 Task (run an approval)
    GET  /v1/tasks                                         -> 200 {"tasks": [Task]}
    GET  /v1/tasks/{id}                                    -> 200 Task, with progress events
    POST /v1/tasks/{id}/cancel                             -> 200 Task

An optional ``Idempotency-Key`` header makes a submission safe to repeat: the same key with
the same body returns the first task; with a different body it is ``409
idempotency_key_reused``. Another user's task id is ``404``, like a missing one.

Submitting a turn needs the ``chat`` scope and counts against the per-account message limit,
like ``POST /v1/conversations/{id}/messages``; submitting an approval needs ``approve``. The
task is filed under the caller's account id and records which credential submitted it; the
worker acts only as that account, through that credential, and stops if it is revoked
(:mod:`.tasks`). A turn is refused at once (``429 token_budget_exceeded``) when the account
has used today's model allowance.

A task that needs the user (``needs_input``, ``needs_approval``) or has finished carries
``attention: true`` until its owner reads it with ``GET /v1/tasks/{id}``. That flag is the
notification a returning user sees in ``prepd tasks``.
"""

# No ``from __future__ import annotations``: FastAPI must see the ``User`` alias defined
# inside add_background_runs as a real type, not a string.
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any

from fastapi import Depends, FastAPI, Header, Request, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, model_validator

from baskd.agent.api_client import BaskdApi
from baskd.agent.auth import Principal
from baskd.agent.auth_routes import AgentAuth
from baskd.agent.loop import Agent, Limits
from baskd.agent.model import Model
from baskd.agent.store import Proposal, Store
from baskd.agent.tasks import (
    Task,
    TaskError,
    TaskKind,
    TaskStore,
    TaskWorker,
    request_hash,
)
from baskd.identity import ActingUser


class ApproveRequest(BaseModel):
    proposal_id: str = Field(min_length=1, max_length=64)
    payload_hash: str = Field(min_length=64, max_length=64)


class TaskIn(BaseModel):
    """A turn (``text``, optionally in an existing conversation) or an approval to run."""

    text: str | None = Field(default=None, min_length=1, max_length=2000)
    conversation_id: str | None = Field(default=None, max_length=64)
    approve: ApproveRequest | None = None

    @model_validator(mode="after")
    def _one_kind(self) -> "TaskIn":
        if (self.text is None) == (self.approve is None):
            raise ValueError("send either text or approve, not both")
        if self.approve is not None and self.conversation_id is not None:
            raise ValueError("an approval task takes its conversation from the proposal")
        return self


class TaskEventOut(BaseModel):
    at: str
    kind: str
    detail: str


class TaskOut(BaseModel):
    id: str
    kind: str
    conversation_id: str
    status: str
    attention: bool
    message: str
    attempts: int
    cancel_requested: bool
    created_at: datetime
    updated_at: datetime
    result: dict[str, Any] | None
    proposal: dict[str, Any] | None
    events: list[TaskEventOut]


class TaskListOut(BaseModel):
    tasks: list[TaskOut]


def add_background_runs(
    app: FastAPI,
    auth: AgentAuth,
    *,
    store: Store,
    api: BaskdApi,
    model: Model | None,
    limits: Limits,
    timezone: str,
    ttl: timedelta,
    enabled: bool,
    agent_disabled: bool,
    writes_disabled: bool,
    lease: timedelta,
    max_attempts: int,
    max_active: int,
    poll_seconds: float,
    start_worker: bool,
) -> TaskWorker:
    """Create the task tables, add the routes, and (if enabled) start the worker thread."""
    tasks = TaskStore(store)

    def make_agent(task_model: Model, task_api: BaskdApi) -> Agent:
        return Agent(task_model, task_api, store, limits, timezone=timezone)

    worker = TaskWorker(
        store,
        tasks,
        api,
        model,
        make_agent,
        ttl,
        lease=lease,
        max_attempts=max_attempts,
        poll_seconds=poll_seconds,
        agent_disabled=agent_disabled,
        writes_disabled=writes_disabled,
        credential_valid=auth.still_valid,
    )

    @app.exception_handler(TaskError)
    async def _task_error(_: Request, exc: TaskError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status,
            content={
                "error": {"code": exc.code, "message": exc.message, "retryable": exc.retryable}
            },
        )

    # Reads and cancels need ``chat``, like reading a conversation's proposals.
    User = Annotated[str, Depends(auth.user("chat"))]
    # Submissions authenticate first; the scope depends on what the body asks for.
    Caller = Annotated[Principal, Depends(auth.principal)]

    def view(task: Task, with_events: bool = True) -> TaskOut:
        result = task.result or {}
        proposal = None
        pid = result.get("proposal_id") or task.request.get("proposal_id")
        if pid:
            found = store.proposal(task.user_id, str(pid))
            proposal = _proposal_view(found, ttl) if found else None
        return TaskOut(
            id=task.id,
            kind=task.kind,
            conversation_id=task.conversation_id,
            status=task.status,
            attention=task.settled and not task.seen,
            message=str(result.get("message", "")) or _progress_message(task),
            attempts=task.attempts,
            cancel_requested=task.cancel_requested,
            created_at=task.created_at,
            updated_at=task.updated_at,
            result=task.result,
            proposal=proposal,
            events=[TaskEventOut(**e) for e in tasks.events(task.id)] if with_events else [],
        )

    @app.post("/v1/tasks", status_code=status.HTTP_202_ACCEPTED, tags=["tasks"])
    def submit_task(
        body: TaskIn,
        http: Request,
        caller: Caller,
        idempotency_key: Annotated[str | None, Header(max_length=200)] = None,
    ) -> TaskOut:
        is_turn = body.approve is None
        user = auth.authorize(http, "chat" if is_turn else "approve", spends=is_turn)
        if not enabled:
            raise TaskError(
                503,
                "background_disabled",
                "Background runs are not enabled on this service; run the request in the "
                "foreground",
            )
        kind: TaskKind
        if body.approve is not None:
            kind, request = "approve", body.approve.model_dump()
        else:
            kind, request = "turn", {"text": body.text}
        digest = request_hash(kind, body.conversation_id, request)
        if idempotency_key:
            existing = tasks.by_key(user, idempotency_key, digest)
            if existing is not None:
                return view(existing)
        if tasks.active_count(user) >= max_active:
            raise TaskError(
                429,
                "too_many_tasks",
                f"You already have {max_active} tasks queued or running; wait for one to "
                "finish or cancel one",
                retryable=True,
            )
        if kind == "approve":
            cid = _check_approval(store, user, request, writes_disabled)
        else:
            cid = _check_turn(store, tasks, user, body.conversation_id, agent_disabled, model)
            _check_budget(store, user, limits)
        task = tasks.create(
            user,
            cid,
            kind,
            request,
            digest=digest,
            idempotency_key=idempotency_key,
            now=datetime.now(UTC),
            credential=ActingUser(caller.account_id, caller.credential_id, caller.kind),
        )
        return view(task)

    @app.get("/v1/tasks", tags=["tasks"])
    def list_tasks(user: User) -> TaskListOut:
        return TaskListOut(tasks=[view(t, with_events=False) for t in tasks.for_user(user)])

    @app.get("/v1/tasks/{task_id}", tags=["tasks"])
    def get_task(task_id: str, user: User) -> TaskOut:
        task = tasks.get(user, task_id)
        if task is None:
            raise TaskError(404, "not_found", "No such task")
        out = view(task)
        tasks.mark_seen(user, task_id)
        return out

    @app.post("/v1/tasks/{task_id}/cancel", tags=["tasks"])
    def cancel_task(task_id: str, user: User) -> TaskOut:
        task = tasks.get(user, task_id)
        if task is None:
            raise TaskError(404, "not_found", "No such task")
        tasks.request_cancel(user, task_id, datetime.now(UTC))
        pid = (task.result or {}).get("proposal_id")
        if task.status == "needs_approval" and pid:
            # The proposal this task is waiting on goes too; it can no longer be approved.
            store.transition(user, str(pid), "pending", "cancelled")
        done = tasks.get(user, task_id)
        assert done is not None
        return view(done)

    if enabled and start_worker:
        worker.start()
    return worker


def _check_turn(
    store: Store,
    tasks: TaskStore,
    user: str,
    conversation_id: str | None,
    agent_disabled: bool,
    model: Model | None,
) -> str:
    if agent_disabled:
        raise TaskError(503, "agent_disabled", "The agent is paused by an operator", True)
    if model is None:
        raise TaskError(503, "model_unavailable", "No language model is configured", True)
    if conversation_id is None:
        return store.create_conversation(user)
    if not store.owns_conversation(user, conversation_id):
        raise TaskError(404, "not_found", "No such conversation")
    if store.is_cancelled(conversation_id):
        raise TaskError(
            409, "conversation_cancelled", "This conversation was cancelled; start a new one"
        )
    if tasks.conversation_busy(conversation_id):
        raise TaskError(
            409,
            "conversation_busy",
            "A background turn for this conversation is still queued or running; wait for it "
            "or cancel it",
        )
    return conversation_id


def _check_budget(store: Store, user: str, limits: Limits) -> None:
    """Refuse a turn now when the account has used today's allowance (the worker checks too)."""
    now = datetime.now(UTC)
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    used = store.tokens_since(user, midnight)
    if used >= limits.daily_tokens:
        raise TaskError(
            429,
            "token_budget_exceeded",
            f"You have used today's model allowance ({used} of {limits.daily_tokens} tokens). "
            "It resets at 00:00 UTC. You can still approve or reject pending proposals.",
        )


def _check_approval(store: Store, user: str, request: dict[str, Any], writes_disabled: bool) -> str:
    """The cheap checks now, so the user hears at once; the worker checks everything again."""
    if writes_disabled:
        raise TaskError(
            503, "writes_disabled", "Changes are paused by an operator; try again later", True
        )
    proposal = store.proposal(user, request["proposal_id"])
    if proposal is None:
        raise TaskError(404, "not_found", "No such proposal")
    if proposal.status != "pending":
        raise TaskError(
            409, "proposal_not_pending", f"This proposal is {proposal.status}, not pending"
        )
    if proposal.payload_hash != request["payload_hash"]:
        raise TaskError(
            409, "proposal_changed", "The approval does not match this proposal's current version"
        )
    return proposal.conversation_id


def _proposal_view(p: Proposal, ttl: timedelta) -> dict[str, Any]:
    return {
        "id": p.id,
        "conversation_id": p.conversation_id,
        "status": p.status,
        "summary": p.summary,
        "changes": p.changes,
        "payload": p.payload,
        "payload_hash": p.payload_hash,
        "outcome": p.outcome,
        "expires_at": (p.created_at + ttl).isoformat(),
    }


def _progress_message(task: Task) -> str:
    if task.status == "queued":
        return "Waiting for a worker."
    if task.status == "running" and task.cancel_requested:
        return "Cancelling: stops before its next step."
    if task.status == "running":
        return f"Running (attempt {task.attempts})."
    return ""
