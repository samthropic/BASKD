"""The agent service's account routes, and the dependency every other route authenticates with.

Routes (all under ``/v1``)::

    POST   /auth/login/start {code_challenge}       -> {authorization_url, state, redirect_uri}
    POST   /auth/login/complete {state, code, code_verifier}
                                                    -> {token, account_id, email, expires_at}
    POST   /auth/logout                                  -> revokes the session presented
    POST   /auth/logout-all                              -> revokes every session of the account
    GET    /auth/sessions      DELETE /auth/sessions/{id}
    GET    /me
    POST   /tokens {name, scopes, expires_in_days}       -> the token, once
    GET    /tokens             DELETE /tokens/{id}
    GET    /connections
    POST   /connections/{provider}/start | /complete     PATCH /connections/trello
    DELETE /connections/{provider}

The ``/connections`` routes hold no provider logic and see no stored token: they forward to
the API service with a user assertion for the caller. Account management (sessions, tokens,
connections) needs a signed-in session; an access token is refused with ``session_required``.
"""

from __future__ import annotations

import secrets
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from fastapi import APIRouter, FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from baskd.agent.accounts import AccountStore, Credential
from baskd.agent.api_client import ApiError
from baskd.agent.auth import (
    SCOPES,
    TOKEN_PREFIX,
    Authenticator,
    AuthError,
    Principal,
    RateLimiter,
    SignIn,
    hash_secret,
)
from baskd.body_limit import BodyLimit
from baskd.identity import ActingUser
from baskd.security_log import security_event

ProviderName = Literal["google", "dropbox", "trello"]
Scope = Literal["chat", "approve"]


class LoginStartIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    #: base64url(SHA-256(code_verifier)), 43 characters (RFC 7636 S256).
    code_challenge: str = Field(pattern=r"^[A-Za-z0-9_-]{43}$")


class LoginCompleteIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    state: str = Field(min_length=16, max_length=256)
    code: str = Field(min_length=1, max_length=4096)
    code_verifier: str = Field(pattern=r"^[A-Za-z0-9._~-]{43,128}$")
    #: What to call this session in ``prepd sessions`` (a host name, say).
    label: str = Field(default="prepd", max_length=80)


class TokenIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=80)
    scopes: list[Scope] = Field(min_length=1, max_length=2)
    expires_in_days: int = Field(default=30, ge=1)


class ConnectCompleteIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    state: str = Field(min_length=16, max_length=256)
    code: str | None = Field(default=None, min_length=1, max_length=4096)
    token: str | None = Field(default=None, min_length=1, max_length=256)


class TrelloListIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    list_id: str = Field(min_length=24, max_length=24)


class AgentAuth:
    """Authentication for one agent app: the dependency, the limits and the account routes."""

    def __init__(
        self,
        accounts: AccountStore,
        authenticator: Authenticator,
        sign_in: SignIn,
        api: Any,
        *,
        login_limit: RateLimiter,
        request_limit: RateLimiter,
        message_limit: RateLimiter,
        max_body_bytes: int = 32768,
        max_tokens: int = 10,
        token_max_days: int = 90,
        trust_forwarded_for: bool = False,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.accounts = accounts
        self._authenticator = authenticator
        self._sign_in = sign_in
        self._api = api
        self._login_limit = login_limit
        self._request_limit = request_limit
        self._message_limit = message_limit
        self._max_body_bytes = max_body_bytes
        self._max_tokens = max_tokens
        self._token_max_days = token_max_days
        self._trust_forwarded_for = trust_forwarded_for
        self._clock = clock

    # -- what the rest of the service uses ------------------------------------------------

    def principal(self, request: Request) -> Principal:
        """Authenticate the request and count it against the account's request limit."""
        principal = self._authenticator.authenticate(request.headers.get("authorization"))
        self._limited(self._request_limit, principal.account_id, principal.account_id, "request")
        request.state.principal = principal
        return principal

    def user(self, scope: str, *, spends: bool = False) -> Callable[[Request], str]:
        """A dependency returning the caller's account id, if their credential has ``scope``.

        ``spends`` marks routes that call the model: they also count against the smaller
        per-account message limit.
        """

        def dependency(request: Request) -> str:
            return self._authorize(self.principal(request), scope, spends)

        return dependency

    def authorize(self, request: Request, scope: str, *, spends: bool = False) -> str:
        """Like :meth:`user`, for a request already authenticated by :meth:`principal`.

        For routes whose scope depends on the body (``POST /v1/tasks``): the request is
        counted once, then checked here for the scope the body needs.
        """
        return self._authorize(request.state.principal, scope, spends)

    def still_valid(self, account_id: str, credential_id: str, kind: str, scope: str) -> bool:
        """Whether a credential seen earlier still stands (see ``Authenticator.still_valid``)."""
        return self._authenticator.still_valid(account_id, credential_id, kind, scope)

    def _authorize(self, principal: Principal, scope: str, spends: bool) -> str:
        if not principal.allows(scope):
            security_event(
                "authorize",
                "denied",
                principal.account_id,
                credential=principal.credential_id,
                reason=f"missing_scope:{scope}",
            )
            raise AuthError(
                403, "insufficient_scope", f"This access token lacks the '{scope}' scope"
            )
        if spends:
            self._limited(
                self._message_limit, principal.account_id, principal.account_id, "message"
            )
        return principal.account_id

    def api(self, request: Request) -> Any:
        """The API client acting as this request's authenticated user, and nobody else."""
        principal: Principal = request.state.principal
        bind = getattr(self._api, "for_user", None)
        if bind is None:
            return self._api
        return bind(ActingUser(principal.account_id, principal.credential_id, principal.kind))

    def install(self, app: FastAPI) -> None:
        """Add the body limit, the error handler and the account routes to ``app``."""
        app.add_middleware(BodyLimit, max_bytes=self._max_body_bytes)

        @app.exception_handler(AuthError)
        async def _auth_error(_: Request, exc: AuthError) -> JSONResponse:
            headers = {"Retry-After": str(exc.retry_after)} if exc.retry_after else None
            if exc.status == 401:
                headers = {"WWW-Authenticate": "Bearer"}
            return JSONResponse(
                status_code=exc.status,
                content={
                    "error": {"code": exc.code, "message": exc.message, "retryable": exc.retryable}
                },
                headers=headers,
            )

        app.include_router(self._router())

    # -- internals ------------------------------------------------------------------------

    def _limited(self, limiter: RateLimiter, key: str, actor: str | None, kind: str) -> None:
        wait = limiter.check(key)
        if wait is not None:
            security_event("rate_limit", "denied", actor, kind=kind)
            raise AuthError(
                429,
                "rate_limited",
                f"Too many requests; try again in {wait} seconds",
                retryable=True,
                retry_after=wait,
            )

    def _client_address(self, request: Request) -> str:
        forwarded = request.headers.get("x-forwarded-for", "")
        if self._trust_forwarded_for and forwarded:
            # Cloud Run's front end appends the address it saw; earlier entries are the client's.
            return forwarded.split(",")[-1].strip()
        return request.client.host if request.client else "unknown"

    def _session(self, request: Request, action: str) -> Principal:
        principal = self.principal(request)
        if principal.kind != "session":
            security_event(
                action,
                "denied",
                principal.account_id,
                credential=principal.credential_id,
                reason="session_required",
            )
            raise AuthError(
                403, "session_required", "Sign in with `prepd login` to do this; a token cannot"
            )
        return principal

    def _forward(
        self, request: Request, method: str, path: str, body: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        api = self.api(request)
        call = getattr(api, "request", None)
        if call is None:
            raise AuthError(501, "connections_unavailable", "Connections are not available here")
        try:
            answer: dict[str, Any] = call(method, path, body)
        except ApiError as error:
            raise AuthError(
                error.status, error.code, error.message, retryable=error.retryable
            ) from None
        return answer

    def _router(self) -> APIRouter:
        router = APIRouter(prefix="/v1")
        now = self._clock

        @router.post("/auth/login/start", tags=["auth"])
        def login_start(body: LoginStartIn, request: Request) -> dict[str, str]:
            self._limited(self._login_limit, self._client_address(request), None, "login")
            return self._sign_in.start(body.code_challenge)

        @router.post("/auth/login/complete", tags=["auth"])
        def login_complete(body: LoginCompleteIn, request: Request) -> dict[str, Any]:
            self._limited(self._login_limit, self._client_address(request), None, "login")
            new = self._sign_in.complete(body.state, body.code, body.code_verifier, body.label)
            return {
                "token": new.token,
                "account_id": new.principal.account_id,
                "email": new.email,
                "expires_at": new.principal.expires_at,
                "created_account": new.created_account,
            }

        @router.post("/auth/logout", tags=["auth"])
        def logout(request: Request) -> dict[str, Any]:
            principal = self._session(request, "session.revoke")
            self.accounts.revoke_session(principal.account_id, principal.credential_id, now())
            security_event(
                "session.revoke",
                "success",
                principal.account_id,
                credential=principal.credential_id,
            )
            return {"revoked": 1}

        @router.post("/auth/logout-all", tags=["auth"])
        def logout_all(request: Request) -> dict[str, Any]:
            principal = self._session(request, "session.revoke_all")
            count = self.accounts.revoke_all_sessions(principal.account_id, now())
            security_event("session.revoke_all", "success", principal.account_id, count=count)
            return {"revoked": count}

        @router.get("/auth/sessions", tags=["auth"])
        def sessions(request: Request) -> dict[str, Any]:
            principal = self.principal(request)
            return {
                "items": [
                    _credential(s) | {"current": s.id == principal.credential_id}
                    for s in self.accounts.sessions(principal.account_id)
                ]
            }

        @router.delete("/auth/sessions/{session_id}", tags=["auth"])
        def revoke_session(session_id: str, request: Request) -> dict[str, Any]:
            principal = self._session(request, "session.revoke")
            # Scoped to the caller's account: another account's session id is "not found".
            if not self.accounts.revoke_session(principal.account_id, session_id, now()):
                security_event("session.revoke", "denied", principal.account_id, reason="not_found")
                raise AuthError(404, "not_found", "No such session")
            security_event("session.revoke", "success", principal.account_id, target=session_id)
            return {"revoked": 1}

        @router.get("/me", tags=["auth"])
        def me(request: Request) -> dict[str, Any]:
            principal = self.principal(request)
            account = self.accounts.account(principal.account_id)
            return {
                "account_id": principal.account_id,
                "email": account.email if account else None,
                "credential": {
                    "id": principal.credential_id,
                    "kind": principal.kind,
                    "scopes": sorted(principal.scopes),
                    "expires_at": principal.expires_at,
                },
            }

        @router.post("/tokens", status_code=201, tags=["tokens"])
        def create_token(body: TokenIn, request: Request) -> dict[str, Any]:
            principal = self._session(request, "token.create")
            if body.expires_in_days > self._token_max_days:
                raise AuthError(
                    422, "invalid_input", f"A token may live at most {self._token_max_days} days"
                )
            live = [
                t
                for t in self.accounts.tokens(principal.account_id)
                if t.revoked_at is None and t.expires_at > now()
            ]
            if len(live) >= self._max_tokens:
                raise AuthError(409, "too_many_tokens", "Revoke a token before creating another")
            secret = TOKEN_PREFIX + _random()
            scopes = tuple(s for s in SCOPES if s in body.scopes)
            expires = now() + timedelta(days=body.expires_in_days)
            token_id = self.accounts.create_token(
                principal.account_id, hash_secret(secret), body.name, scopes, expires, now()
            )
            security_event("token.create", "success", principal.account_id, target=token_id)
            return {
                "id": token_id,
                "name": body.name,
                "scopes": list(scopes),
                "expires_at": expires,
                "token": secret,
            }

        @router.get("/tokens", tags=["tokens"])
        def list_tokens(request: Request) -> dict[str, Any]:
            principal = self.principal(request)
            return {"items": [_credential(t) for t in self.accounts.tokens(principal.account_id)]}

        @router.delete("/tokens/{token_id}", tags=["tokens"])
        def revoke_token(token_id: str, request: Request) -> dict[str, Any]:
            principal = self._session(request, "token.revoke")
            if not self.accounts.revoke_token(principal.account_id, token_id, now()):
                security_event("token.revoke", "denied", principal.account_id, reason="not_found")
                raise AuthError(404, "not_found", "No such token")
            security_event("token.revoke", "success", principal.account_id, target=token_id)
            return {"revoked": 1}

        @router.get("/connections", tags=["connections"])
        def connections(request: Request) -> dict[str, Any]:
            self.principal(request)
            return self._forward(request, "GET", "/connections")

        @router.post("/connections/{provider}/start", tags=["connections"])
        def connect_start(provider: ProviderName, request: Request) -> dict[str, Any]:
            self._session(request, "connection.start")
            return self._forward(request, "POST", f"/connections/{provider}/start", {})

        @router.post("/connections/{provider}/complete", tags=["connections"])
        def connect_complete(
            provider: ProviderName, body: ConnectCompleteIn, request: Request
        ) -> dict[str, Any]:
            self._session(request, "connection.complete")
            return self._forward(
                request,
                "POST",
                f"/connections/{provider}/complete",
                body.model_dump(exclude_none=True),
            )

        @router.patch("/connections/trello", tags=["connections"])
        def connect_configure(body: TrelloListIn, request: Request) -> dict[str, Any]:
            self._session(request, "connection.configure")
            return self._forward(request, "PATCH", "/connections/trello", body.model_dump())

        @router.delete("/connections/{provider}", tags=["connections"])
        def disconnect(provider: ProviderName, request: Request) -> dict[str, Any]:
            self._session(request, "connection.disconnect")
            return self._forward(request, "DELETE", f"/connections/{provider}")

        return router


def _credential(credential: Credential) -> dict[str, Any]:
    return {
        "id": credential.id,
        "name": credential.name,
        "scopes": list(credential.scopes),
        "created_at": credential.created_at,
        "expires_at": credential.expires_at,
        "last_used_at": credential.last_used_at,
        "revoked": credential.revoked_at is not None,
    }


def _random() -> str:
    return secrets.token_urlsafe(32)
