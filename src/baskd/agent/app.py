"""The agent service's HTTP API (run with ``uvicorn baskd.agent.app:create_agent_app --factory``).

Every route except ``/health`` needs ``Authorization: Bearer <access key>``. The service
stores only SHA-256 hashes of the keys (``BASKD_AGENT_KEYS="user:hash,..."``); the user id
behind the matching hash is the acting user for everything the request does. Make a key with
``python -m baskd.agent.keys <user>``.

Routes::

    POST /v1/conversations                       -> 201 {"id"}
    POST /v1/conversations/{id}/messages {text}  -> 200 Reply
    GET  /v1/proposals/{id}                      -> 200 Proposal
    POST /v1/proposals/{id}/approve {payload_hash} -> 200 Proposal (with outcome)
    POST /v1/proposals/{id}/reject               -> 200 Proposal
    POST /v1/conversations/{id}/cancel           -> 200 {conversation_id, cancelled_proposals}
    POST /v1/tasks, GET /v1/tasks[/{id}], POST /v1/tasks/{id}/cancel  (background runs,
                                                  :mod:`baskd.agent.task_api`)

Errors use the API service's envelope: ``{"error": {"code", "message", "retryable"}}``.
"""

import hashlib
import hmac
from datetime import timedelta
from typing import Annotated, Any, Literal

import anthropic
import httpx2
from fastapi import Depends, FastAPI, Header, Request, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from pydantic_settings import BaseSettings, SettingsConfigDict

from baskd.agent.api_client import BaskdApi, HttpBaskdApi, metadata_identity_token
from baskd.agent.approvals import ApprovalError, approve, reject
from baskd.agent.loop import CANCELLED_MESSAGE, Agent, Limits
from baskd.agent.model import DEFAULT_MODEL, ClaudeModel, Model, ModelUnavailable
from baskd.agent.store import Proposal, Store
from baskd.agent.task_api import add_background_runs


class AgentSettings(BaseSettings):
    """Configuration from ``BASKD_AGENT_*`` environment variables."""

    model_config = SettingsConfigDict(env_prefix="BASKD_AGENT_", env_file=".env", extra="ignore")

    api_url: str = "http://localhost:8000"
    #: When set (on Cloud Run), call the API with an identity token for this audience.
    api_audience: str | None = None
    db_path: str = "prepd.sqlite3"
    #: ``postgresql://...`` (Cloud SQL on the deployed service). When set it wins over
    #: ``db_path``, and state survives restarts. It holds a password: keep it in a secret.
    database_url: str | None = None
    #: ``user:sha256hex`` pairs, comma separated.
    keys: str = ""
    anthropic_api_key: str | None = None
    model: str = DEFAULT_MODEL
    effort: Literal["low", "medium", "high"] = "medium"
    timezone: str = "America/New_York"
    max_model_calls: int = Field(default=6, ge=1, le=20)
    max_tool_calls: int = Field(default=8, ge=1, le=30)
    timeout_seconds: float = Field(default=90.0, gt=0, le=600)
    proposal_ttl_minutes: int = Field(default=30, ge=1, le=24 * 60)
    #: Operator switch: when true, new requests to the model are refused (reads of stored
    #: proposals and approvals of pending ones still work).
    disable_agent: bool = False
    #: Operator switch: when true, approvals are refused (503 writes_disabled) and nothing is
    #: written to any provider. Pending proposals stay pending and can be approved later.
    disable_writes: bool = False
    #: Background runs (``/v1/tasks``) and the worker thread that runs them. Needs a
    #: database that outlives the instance and CPU between requests (see DESIGN.md P9).
    background: bool = False
    #: A background turn is not bound by an HTTP request, so it may run longer.
    task_timeout_seconds: float = Field(default=240.0, gt=0, le=1800)
    #: How long a worker's claim lasts without renewal; it renews before every step.
    task_lease_seconds: int = Field(default=120, ge=10, le=3600)
    task_max_attempts: int = Field(default=2, ge=1, le=5)
    max_active_tasks: int = Field(default=3, ge=1, le=50)
    task_poll_seconds: float = Field(default=2.0, gt=0, le=60)

    def key_hashes(self) -> dict[str, str]:
        """sha256 hex → user id."""
        pairs = (item.strip() for item in self.keys.split(",") if item.strip())
        out = {}
        for pair in pairs:
            user, _, digest = pair.partition(":")
            if not user or len(digest) != 64:
                raise ValueError("BASKD_AGENT_KEYS entries must look like user:<64 hex chars>")
            out[digest.lower()] = user
        return out


class MessageIn(BaseModel):
    text: str = Field(min_length=1, max_length=2000)


class ApproveIn(BaseModel):
    payload_hash: str = Field(min_length=64, max_length=64)


class ProposalOut(BaseModel):
    id: str
    conversation_id: str
    status: str
    summary: str
    changes: list[dict[str, str]]
    payload: dict[str, Any]
    payload_hash: str
    outcome: dict[str, Any] | None


class ToolCallOut(BaseModel):
    name: str
    ok: bool
    summary: str


class ReplyOut(BaseModel):
    conversation_id: str
    status: str
    message: str
    proposal: ProposalOut | None
    tool_calls: list[ToolCallOut]


class ConversationOut(BaseModel):
    id: str


class CancelOut(BaseModel):
    conversation_id: str
    cancelled_proposals: list[str]
    message: str


class ServiceError(Exception):
    def __init__(self, status: int, code: str, message: str, retryable: bool = False) -> None:
        super().__init__(message)
        self.status, self.code, self.message, self.retryable = status, code, message, retryable


def create_agent_app(
    settings: AgentSettings | None = None,
    *,
    model: Model | None = None,
    api: BaskdApi | None = None,
    store: Store | None = None,
    start_worker: bool = True,
) -> FastAPI:
    settings = settings if settings is not None else AgentSettings()
    keys = settings.key_hashes()
    store = store if store is not None else Store(settings.database_url or settings.db_path)
    api = api if api is not None else _http_api(settings)
    if model is None and settings.anthropic_api_key:
        model = ClaudeModel(
            anthropic.Anthropic(api_key=settings.anthropic_api_key, timeout=60.0),
            model=settings.model,
            effort=settings.effort,
        )
    limits = Limits(settings.max_model_calls, settings.max_tool_calls, settings.timeout_seconds)
    ttl = timedelta(minutes=settings.proposal_ttl_minutes)

    app = FastAPI(
        title="Prepd agent service",
        version="0.4.0",
        description="Natural-language meeting prep. Proposes changes; executes only approved ones.",
    )

    @app.exception_handler(ServiceError)
    async def _service_error(_: Request, exc: ServiceError) -> JSONResponse:
        return _error(exc.status, exc.code, exc.message, exc.retryable)

    @app.exception_handler(ApprovalError)
    async def _approval_error(_: Request, exc: ApprovalError) -> JSONResponse:
        return _error(exc.status, exc.code, exc.message, False)

    def current_user(authorization: Annotated[str | None, Header()] = None) -> str:
        scheme, _, key = (authorization or "").partition(" ")
        if scheme.lower() != "bearer" or not key:
            raise ServiceError(401, "unauthorized", "Send Authorization: Bearer <access key>")
        digest = hashlib.sha256(key.strip().encode()).hexdigest()
        for known, user in keys.items():
            if hmac.compare_digest(known, digest):
                return user
        raise ServiceError(401, "unauthorized", "Unknown or revoked access key")

    User = Annotated[str, Depends(current_user)]

    @app.get("/health", tags=["health"])
    def health() -> dict[str, Any]:
        return {"status": "ok", "model_configured": model is not None}

    @app.post("/v1/conversations", status_code=status.HTTP_201_CREATED)
    def new_conversation(user: User) -> ConversationOut:
        return ConversationOut(id=store.create_conversation(user))

    @app.post("/v1/conversations/{conversation_id}/messages")
    def send_message(conversation_id: str, body: MessageIn, user: User) -> ReplyOut:
        if not store.owns_conversation(user, conversation_id):
            raise ServiceError(404, "not_found", "No such conversation")
        if store.is_cancelled(conversation_id):
            raise ServiceError(
                409, "conversation_cancelled", "This conversation was cancelled; start a new one"
            )
        if settings.disable_agent:
            raise ServiceError(503, "agent_disabled", "The agent is paused by an operator", True)
        if model is None:
            raise ServiceError(503, "model_unavailable", "No language model is configured", True)
        agent = Agent(model, api, store, limits, timezone=settings.timezone)
        try:
            turn = agent.handle(user, conversation_id, body.text)
        except ModelUnavailable as error:
            raise ServiceError(
                503, "model_unavailable", "The language model is unavailable; try again", True
            ) from error
        return ReplyOut(
            conversation_id=conversation_id,
            status=turn.status,
            message=turn.message,
            proposal=_proposal_out(turn.proposal) if turn.proposal else None,
            tool_calls=[ToolCallOut(**t.__dict__) for t in turn.tool_calls],
        )

    @app.post("/v1/conversations/{conversation_id}/cancel")
    def cancel_conversation(conversation_id: str, user: User) -> CancelOut:
        if not store.owns_conversation(user, conversation_id):
            raise ServiceError(404, "not_found", "No such conversation")
        cancelled = store.cancel(user, conversation_id)
        return CancelOut(
            conversation_id=conversation_id,
            cancelled_proposals=cancelled,
            message=CANCELLED_MESSAGE,
        )

    @app.get("/v1/proposals/{proposal_id}")
    def get_proposal(proposal_id: str, user: User) -> ProposalOut:
        proposal = store.proposal(user, proposal_id)
        if proposal is None:
            raise ServiceError(404, "not_found", "No such proposal")
        return _proposal_out(proposal)

    @app.post("/v1/proposals/{proposal_id}/approve")
    def approve_proposal(proposal_id: str, body: ApproveIn, user: User) -> ProposalOut:
        if settings.disable_writes:
            raise ServiceError(
                503, "writes_disabled", "Changes are paused by an operator; try again later", True
            )
        return _proposal_out(approve(store, api, user, proposal_id, body.payload_hash, ttl))

    @app.post("/v1/proposals/{proposal_id}/reject")
    def reject_proposal(proposal_id: str, user: User) -> ProposalOut:
        return _proposal_out(reject(store, user, proposal_id))

    app.state.store = store
    app.state.worker = add_background_runs(
        app,
        current_user,
        store=store,
        api=api,
        model=model,
        limits=Limits(
            settings.max_model_calls, settings.max_tool_calls, settings.task_timeout_seconds
        ),
        timezone=settings.timezone,
        ttl=ttl,
        enabled=settings.background,
        agent_disabled=settings.disable_agent,
        writes_disabled=settings.disable_writes,
        lease=timedelta(seconds=settings.task_lease_seconds),
        max_attempts=settings.task_max_attempts,
        max_active=settings.max_active_tasks,
        poll_seconds=settings.task_poll_seconds,
        start_worker=start_worker,
    )
    return app


def _http_api(settings: AgentSettings) -> HttpBaskdApi:  # pragma: no cover - wiring only
    client = httpx2.Client(base_url=settings.api_url, timeout=30.0)
    if settings.api_audience:
        return HttpBaskdApi(client, metadata_identity_token(settings.api_audience))
    return HttpBaskdApi(client)


def _proposal_out(p: Proposal) -> ProposalOut:
    return ProposalOut(
        id=p.id,
        conversation_id=p.conversation_id,
        status=p.status,
        summary=p.summary,
        changes=p.changes,
        payload=p.payload,
        payload_hash=p.payload_hash,
        outcome=p.outcome,
    )


def _error(status_code: int, code: str, message: str, retryable: bool) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={"error": {"code": code, "message": message, "retryable": retryable}},
    )
