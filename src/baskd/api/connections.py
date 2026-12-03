"""``/connections``: a user's own links to Google Calendar, Dropbox and Trello.

Only available in ``user`` mode, and every route acts on the account named by the verified
user assertion: there is no account id in any path, query or body. Changing a connection
(start, complete, configure, disconnect) needs a signed-in session; a personal access token
may only look. Responses never contain a provider token.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from fastapi import APIRouter, Request, status
from pydantic import BaseModel, ConfigDict, Field

from baskd.api.dependencies import User
from baskd.api.errors import documented_errors
from baskd.connections.service import ConnectionService, ConnectionView

router = APIRouter(prefix="/connections", tags=["connections"])

ProviderName = Literal["google", "dropbox", "trello"]

_ERRORS = documented_errors(
    status.HTTP_400_BAD_REQUEST,
    status.HTTP_401_UNAUTHORIZED,
    status.HTTP_403_FORBIDDEN,
    status.HTTP_409_CONFLICT,
    status.HTTP_501_NOT_IMPLEMENTED,
    status.HTTP_503_SERVICE_UNAVAILABLE,
)


class ConnectionOut(BaseModel):
    provider: str
    status: Literal["connected", "needs_attention", "not_connected"]
    available: bool
    account: str | None = None
    scopes: list[str] = []
    expires_at: datetime | None = None
    connected_at: datetime | None = None
    detail: str = ""
    settings: dict[str, Any] = {}
    choices: list[dict[str, str]] = []


class ConnectionList(BaseModel):
    items: list[ConnectionOut]


class StartOut(BaseModel):
    provider: str
    kind: Literal["code", "token"]
    authorization_url: str
    state: str
    redirect_uri: str | None


class CompleteIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    state: str = Field(min_length=16, max_length=256)
    #: Google and Dropbox: the authorization code the browser came back with.
    code: str | None = Field(default=None, min_length=1, max_length=4096)
    #: Trello: the token the user copied from trello.com.
    token: str | None = Field(default=None, min_length=1, max_length=256)


class ConfigureIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    list_id: str = Field(min_length=24, max_length=24)


class DisconnectOut(BaseModel):
    provider: str
    removed: bool
    #: False: the provider did not confirm revocation; remove Prepd in its settings too.
    revoked: bool


def _service(request: Request) -> ConnectionService:
    service: ConnectionService = request.app.state.user_access.connections
    return service


def _out(view: ConnectionView) -> ConnectionOut:
    return ConnectionOut(**view.__dict__)


@router.get("", summary="List my provider connections", responses=_ERRORS)
def list_connections(user: User, request: Request) -> ConnectionList:
    return ConnectionList(items=[_out(v) for v in _service(request).views(user.account_id)])


@router.post("/{provider}/start", summary="Start connecting a provider", responses=_ERRORS)
def start_connection(provider: ProviderName, user: User, request: Request) -> StartOut:
    return StartOut(**_service(request).start(user, provider).__dict__)


@router.post("/{provider}/complete", summary="Finish connecting a provider", responses=_ERRORS)
def complete_connection(
    provider: ProviderName, body: CompleteIn, user: User, request: Request
) -> ConnectionOut:
    request.state.provider_called = True
    view = _service(request).complete(user, provider, body.state, code=body.code, token=body.token)
    return _out(view)


@router.patch("/trello", summary="Choose the Trello list for prep issues", responses=_ERRORS)
def configure_trello(body: ConfigureIn, user: User, request: Request) -> ConnectionOut:
    request.state.provider_called = True
    return _out(_service(request).choose_trello_list(user, body.list_id))


@router.delete("/{provider}", summary="Disconnect a provider", responses=_ERRORS)
def disconnect(provider: ProviderName, user: User, request: Request) -> DisconnectOut:
    request.state.provider_called = True
    removed, revoked = _service(request).disconnect(user, provider)
    return DisconnectOut(provider=provider, removed=removed, revoked=revoked)
