"""The whole Level 4 stack in memory: agent service -> API service (user mode) -> fake providers.

Nothing is mocked between the services: the agent's real HTTP client signs a real assertion
and calls the real API app, whose connection service talks to :class:`FakeProviders`. The
per-user providers are the in-memory ones, wrapped so each test can see *whose* token every
provider object was built with.
"""

from __future__ import annotations

import os
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import httpx2
from cloud_storage_api import DocumentStorage, PermissionDeniedError
from fastapi import FastAPI
from fastapi.testclient import TestClient
from issue_tracker_contract import IssueProvider

from baskd.agent.accounts import AccountStore
from baskd.agent.api_client import HttpBaskdApi
from baskd.agent.app import AgentSettings, create_agent_app
from baskd.agent.model import ScriptedModel
from baskd.agent.store import Store
from baskd.app import create_app
from baskd.connections.service import Access, ConnectionService
from baskd.connections.store import ConnectionStore
from baskd.connections.vault import TokenCipher, generate_key
from baskd.errors import ProviderAuthError
from baskd.identity import ActingUser, AssertionSigner, generate_keypair
from baskd.oauth_client import DROPBOX, GOOGLE, OAuthCodeClient
from baskd.ports import CalendarProvider
from baskd.settings import Settings
from baskd.user_access import ConfiguredUserProviders, UserAccess
from baskd.workflow.controlled import FailingDocumentStorage
from prepd.auth import pkce_pair
from tests.conftest import FailingProvider
from tests.fake_oauth import (
    DROPBOX_CLIENT,
    GOOGLE_CLIENT,
    LIST_A,
    REDIRECT,
    TRELLO_KEY,
    FakeProviders,
)

PG_URL = os.environ.get("BASKD_AGENT_TEST_DATABASE_URL")


class Clock:
    """A clock tests can move."""

    def __init__(self) -> None:
        self.now = datetime.now(UTC)

    def __call__(self) -> datetime:
        return self.now


@dataclass
class RecordingProviders:
    """In-memory providers per account, noting which provider user each token belongs to.

    A token the fake providers no longer know (revoked there) yields a provider that fails
    the way a real one does when it rejects a token.
    """

    fake: FakeProviders
    settings: Settings
    built: list[tuple[str, str, str | None]] = field(default_factory=list)

    def __post_init__(self) -> None:
        self._memory = ConfiguredUserProviders(self.settings)

    def calendar(self, access: Access) -> CalendarProvider:
        owner = self._note(access)
        if owner is None:
            return cast(CalendarProvider, FailingProvider(ProviderAuthError("token rejected")))
        return self._memory.calendar(access)

    def storage(self, access: Access) -> DocumentStorage:
        if self._note(access) is None:
            return FailingDocumentStorage(PermissionDeniedError)
        return self._memory.storage(access)

    def issues(self, access: Access) -> IssueProvider:
        self._note(access)
        return self._memory.issues(access)

    def _note(self, access: Access) -> str | None:
        owner = self.fake.owner_of(access.token)
        self.built.append((access.account_id, access.provider, owner))
        return owner


@dataclass
class Stack:
    fake: FakeProviders
    clock: Clock
    api_app: FastAPI
    api: TestClient
    agent_app: FastAPI
    agent: TestClient
    signer: AssertionSigner
    providers: RecordingProviders
    connections: ConnectionService
    connection_store: ConnectionStore
    accounts: AccountStore
    store: Store
    location: str
    crypto: dict[str, str]

    def assertion(
        self, account_id: str, kind: str = "session", sid: str = "sess_test"
    ) -> dict[str, str]:
        """Headers for calling the API service directly as ``account_id``."""
        token = self.signer.sign(ActingUser(account_id, sid, kind))
        return {"X-Prepd-User-Assertion": token}


def build_stack(
    location: str | None = None,
    *,
    script: list[Any] | None = None,
    fake: FakeProviders | None = None,
    crypto: dict[str, str] | None = None,
    start_worker: bool = False,
    **agent_settings: Any,
) -> Stack:
    """Build both services on ``location`` (default: fresh in-memory databases).

    Passing the ``fake`` and ``crypto`` of an earlier stack with the same ``location`` is a
    restart: new processes, same database, same secrets.
    """
    fake = fake or FakeProviders()
    clock = Clock()
    if crypto is None:
        private, public = generate_keypair()
        crypto = {"private": private, "public": public, "fernet": generate_key()}
    keys = crypto
    location = location or ":memory:"
    settings = Settings(
        _env_file=None,
        auth_mode="user",
        assertion_public_key=keys["public"],
        token_encryption_keys=keys["fernet"],
        google_oauth_client_id=GOOGLE_CLIENT[0],
        google_oauth_client_secret=GOOGLE_CLIENT[1],
        dropbox_app_key=DROPBOX_CLIENT[0],
        dropbox_app_secret=DROPBOX_CLIENT[1],
        trello_api_key=TRELLO_KEY,
        oauth_redirect_uri=REDIRECT,
    )
    connection_store = ConnectionStore(location)
    connections = ConnectionService(
        connection_store,
        TokenCipher(keys["fernet"]),
        google=OAuthCodeClient(GOOGLE, *GOOGLE_CLIENT, REDIRECT, mount=fake.mount),
        dropbox=OAuthCodeClient(DROPBOX, *DROPBOX_CLIENT, REDIRECT, mount=fake.mount),
        trello_api_key=TRELLO_KEY,
        http=fake.session,
        clock=clock,
    )
    providers = RecordingProviders(fake, settings)
    api_app = create_app(settings=settings, user_access=UserAccess(connections, providers))
    api = TestClient(api_app)
    signer = AssertionSigner(keys["private"])
    store, accounts = Store(location), AccountStore(location)
    agent_app = create_agent_app(
        AgentSettings(_env_file=None, **agent_settings),
        model=ScriptedModel(script or []),
        api=HttpBaskdApi(cast(httpx2.Client, api), signer=signer),
        store=store,
        accounts=accounts,
        google=OAuthCodeClient(GOOGLE, *GOOGLE_CLIENT, REDIRECT, mount=fake.mount),
        start_worker=start_worker,
    )
    return Stack(
        fake,
        clock,
        api_app,
        api,
        agent_app,
        TestClient(agent_app),
        signer,
        providers,
        connections,
        connection_store,
        accounts,
        store,
        location,
        keys,
    )


def database(kind: str, tmp_path: Path) -> str:
    """A database location for a parametrised test (``sqlite`` or ``postgres``)."""
    if kind == "sqlite":
        return str(tmp_path / "prepd.sqlite3")
    assert PG_URL, "caller must skip when BASKD_AGENT_TEST_DATABASE_URL is unset"
    return PG_URL


def unique_user(prefix: str = "user") -> str:
    """A provider-side user name no other test (or earlier run on Postgres) has used."""
    return f"{prefix}{uuid.uuid4().hex[:10]}"


def sign_in(stack: Stack, user: str = "alice") -> dict[str, str]:
    """Sign ``user`` in through the full flow; returns the session's Authorization header."""
    verifier, challenge = pkce_pair()
    started = stack.agent.post("/v1/auth/login/start", json={"code_challenge": challenge})
    assert started.status_code == 200, started.text
    back = stack.fake.browser(started.json()["authorization_url"], user)
    done = stack.agent.post(
        "/v1/auth/login/complete",
        json={"state": back["state"], "code": back["code"], "code_verifier": verifier},
    )
    assert done.status_code == 200, done.text
    stack.fake.secrets.append(done.json()["token"])
    return {"Authorization": f"Bearer {done.json()['token']}"}


def account_of(stack: Stack, headers: dict[str, str]) -> str:
    return str(stack.agent.get("/v1/me", headers=headers).json()["account_id"])


def connect(stack: Stack, headers: dict[str, str], provider: str, user: str = "alice") -> Any:
    """Connect one provider for the signed-in caller, as provider-side ``user``."""
    started = stack.agent.post(f"/v1/connections/{provider}/start", headers=headers)
    assert started.status_code == 200, started.text
    flow = started.json()
    if provider == "trello":
        body = {"state": flow["state"], "token": stack.fake.trello_token(user)}
    else:
        back = stack.fake.browser(flow["authorization_url"], user)
        body = {"state": back["state"], "code": back["code"]}
    done = stack.agent.post(f"/v1/connections/{provider}/complete", json=body, headers=headers)
    assert done.status_code == 200, done.text
    if provider == "trello":
        done = stack.agent.patch(
            "/v1/connections/trello", json={"list_id": LIST_A}, headers=headers
        )
        assert done.status_code == 200, done.text
    return done.json()


def connect_all(stack: Stack, headers: dict[str, str], user: str = "alice") -> None:
    for provider in ("google", "dropbox", "trello"):
        connect(stack, headers, provider, user)
