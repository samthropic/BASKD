"""The agent service's HTTP API (run with ``uvicorn baskd.agent.app:create_agent_app --factory``).

Every route except ``/health`` and the two sign-in routes needs
``Authorization: Bearer <credential>``: a session from ``prepd login``, a personal access
token, or an operator key (``BASKD_AGENT_KEYS="account:hash,..."``, made with
``python -m baskd.agent.keys <account>``). Only hashes are stored. The account behind the
credential is the acting user for everything the request does (:mod:`baskd.agent.auth`), and
the API service is called with a signed assertion naming that account. The account routes
(sign-in, sessions, tokens, connections) are in :mod:`baskd.agent.auth_routes`.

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

from datetime import timedelta
from typing import Annotated, Any, Literal

import anthropic
import httpx2
from fastapi import Depends, FastAPI, Request, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

from baskd import __version__
from baskd.agent.accounts import AccountStore
from baskd.agent.api_client import BaskdApi, HttpBaskdApi, metadata_identity_token
from baskd.agent.approvals import ApprovalError, approve, reject
from baskd.agent.auth import Authenticator, RateLimiter, SignIn
from baskd.agent.auth_routes import AgentAuth
from baskd.agent.loop import CANCELLED_MESSAGE, Agent, Limits, TokenBudgetExceeded
from baskd.agent.model import DEFAULT_MODEL, ClaudeModel, Model, ModelUnavailable
from baskd.agent.store import Proposal, Store
from baskd.agent.task_api import add_background_runs
from baskd.identity import AssertionSigner
from baskd.oauth_client import GOOGLE, OAuthCodeClient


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
    #: Model tokens (input + output) per user per UTC day; past it, turns get 429.
    daily_token_budget: int = Field(default=300_000, ge=1_000)
    #: Operator switch: when true, new requests to the model are refused (reads of stored
    #: proposals and approvals of pending ones still work).
    disable_agent: bool = False
    #: Operator switch: when true, approvals are refused (503 writes_disabled) and nothing is
    #: written to any provider. Pending proposals stay pending and can be approved later.
    disable_writes: bool = False
    #: Background runs (``/v1/tasks``) and the worker thread that runs them. Needs a
    #: database that outlives the instance and CPU between requests (see DESIGN.md P12).
    background: bool = False
    #: A background turn is not bound by an HTTP request, so it may run longer.
    task_timeout_seconds: float = Field(default=240.0, gt=0, le=1800)
    #: How long a worker's claim lasts without renewal; it renews before every step.
    task_lease_seconds: int = Field(default=120, ge=10, le=3600)
    task_max_attempts: int = Field(default=2, ge=1, le=5)
    max_active_tasks: int = Field(default=3, ge=1, le=50)
    task_poll_seconds: float = Field(default=2.0, gt=0, le=60)

    #: Level 4. PEM private key (EC P-256) that signs the user assertion sent to the API
    #: service (``python -m baskd.identity <dir>`` makes a pair). A secret.
    assertion_private_key: SecretStr | None = None
    assertion_ttl_seconds: int = Field(default=60, ge=5, le=300)
    #: Google OAuth client ("Web application") used for sign-in. The secret stays here.
    google_client_id: str | None = None
    google_client_secret: SecretStr | None = None
    #: Where Google sends the browser back: the ``prepd`` client's loopback listener.
    oauth_redirect_uri: str = "http://127.0.0.1:8765/callback"
    #: Who may create an account: emails and ``@domains``, comma separated. Empty: anyone
    #: Google lets through (while the OAuth consent screen is in testing, its test users).
    signup_allowlist: str = ""
    session_days: int = Field(default=30, ge=1, le=365)
    session_idle_days: int = Field(default=14, ge=1, le=365)
    token_max_days: int = Field(default=90, ge=1, le=365)
    #: Per client address, for the two sign-in routes.
    login_rate_per_minute: int = Field(default=10, ge=1)
    #: Per account, all authenticated routes.
    request_rate_per_minute: int = Field(default=120, ge=1)
    #: Per account, routes that call the model (the ones that cost money).
    message_rate_per_minute: int = Field(default=20, ge=1)
    #: Largest request body accepted, in bytes (413 above it).
    max_body_bytes: int = Field(default=32768, ge=1024, le=1048576)
    #: Set only behind a proxy that appends the client address (Cloud Run does).
    trust_forwarded_for: bool = False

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
    accounts: AccountStore | None = None,
    google: OAuthCodeClient | None = None,
    start_worker: bool = True,
) -> FastAPI:
    settings = settings if settings is not None else AgentSettings()
    keys = settings.key_hashes()
    store = store if store is not None else Store(settings.database_url or settings.db_path)
    # Accounts live in the same database as the conversations they own.
    accounts = accounts if accounts is not None else AccountStore(store.location)
    api = api if api is not None else _http_api(settings)
    auth = AgentAuth(
        accounts,
        Authenticator(accounts, keys, idle_timeout=timedelta(days=settings.session_idle_days)),
        SignIn(
            accounts,
            google if google is not None else _google_client(settings),
            allowlist=settings.signup_allowlist,
            session_lifetime=timedelta(days=settings.session_days),
        ),
        api,
        login_limit=RateLimiter(settings.login_rate_per_minute),
        request_limit=RateLimiter(settings.request_rate_per_minute),
        message_limit=RateLimiter(settings.message_rate_per_minute),
        max_body_bytes=settings.max_body_bytes,
        token_max_days=settings.token_max_days,
        trust_forwarded_for=settings.trust_forwarded_for,
    )
    if model is None and settings.anthropic_api_key:
        model = ClaudeModel(
            anthropic.Anthropic(api_key=settings.anthropic_api_key, timeout=60.0),
            model=settings.model,
            effort=settings.effort,
        )
    limits = Limits(
        settings.max_model_calls,
        settings.max_tool_calls,
        settings.timeout_seconds,
        daily_tokens=settings.daily_token_budget,
    )
    ttl = timedelta(minutes=settings.proposal_ttl_minutes)

    app = FastAPI(
        title="Prepd agent service",
        version=__version__,
        description="Natural-language meeting prep. Proposes changes; executes only approved ones.",
    )

    @app.exception_handler(ServiceError)
    async def _service_error(_: Request, exc: ServiceError) -> JSONResponse:
        return _error(exc.status, exc.code, exc.message, exc.retryable)

    @app.exception_handler(ApprovalError)
    async def _approval_error(_: Request, exc: ApprovalError) -> JSONResponse:
        return _error(exc.status, exc.code, exc.message, False)

    auth.install(app)
    # The account id of the authenticated caller; the value comes from the credential only.
    User = Annotated[str, Depends(auth.user("chat"))]
    Spender = Annotated[str, Depends(auth.user("chat", spends=True))]
    Approver = Annotated[str, Depends(auth.user("approve"))]

    @app.get("/health", tags=["health"])
    def health() -> dict[str, Any]:
        return {"status": "ok", "model_configured": model is not None}

    @app.post("/v1/conversations", status_code=status.HTTP_201_CREATED)
    def new_conversation(user: User) -> ConversationOut:
        return ConversationOut(id=store.create_conversation(user))

    @app.post("/v1/conversations/{conversation_id}/messages")
    def send_message(
        conversation_id: str, body: MessageIn, user: Spender, request: Request
    ) -> ReplyOut:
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
        agent = Agent(model, auth.api(request), store, limits, timezone=settings.timezone)
        try:
            turn = agent.handle(user, conversation_id, body.text)
        except ModelUnavailable as error:
            raise ServiceError(
                503, "model_unavailable", "The language model is unavailable; try again", True
            ) from error
        except TokenBudgetExceeded as error:
            raise ServiceError(
                429,
                "token_budget_exceeded",
                f"You have used today's model allowance ({error.used} of {error.limit} tokens). "
                "It resets at 00:00 UTC. You can still approve or reject pending proposals, or "
                "run `prepd prep` without the agent.",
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
    def approve_proposal(
        proposal_id: str, body: ApproveIn, user: Approver, request: Request
    ) -> ProposalOut:
        if settings.disable_writes:
            raise ServiceError(
                503, "writes_disabled", "Changes are paused by an operator; try again later", True
            )
        acting = auth.api(request)
        return _proposal_out(approve(store, acting, user, proposal_id, body.payload_hash, ttl))

    @app.post("/v1/proposals/{proposal_id}/reject")
    def reject_proposal(proposal_id: str, user: Approver) -> ProposalOut:
        return _proposal_out(reject(store, user, proposal_id))

    app.state.store = store
    app.state.accounts = accounts
    app.state.worker = add_background_runs(
        app,
        auth,
        store=store,
        api=api,
        model=model,
        limits=Limits(
            settings.max_model_calls,
            settings.max_tool_calls,
            settings.task_timeout_seconds,
            daily_tokens=settings.daily_token_budget,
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
    signer = None
    if settings.assertion_private_key is not None:
        signer = AssertionSigner(
            settings.assertion_private_key.get_secret_value(), settings.assertion_ttl_seconds
        )
    if settings.api_audience:
        return HttpBaskdApi(client, metadata_identity_token(settings.api_audience), signer)
    return HttpBaskdApi(client, signer=signer)


def _google_client(settings: AgentSettings) -> OAuthCodeClient | None:
    if not settings.google_client_id or settings.google_client_secret is None:
        return None
    return OAuthCodeClient(
        GOOGLE,
        settings.google_client_id,
        settings.google_client_secret.get_secret_value(),
        settings.oauth_redirect_uri,
    )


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
