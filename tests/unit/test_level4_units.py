"""Level 4 building blocks on their own: assertions, the vault, the stores, limits, wiring."""

from __future__ import annotations

import json
import time
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import requests
from fastapi.testclient import TestClient
from joserfc import jwt
from joserfc.jwk import ECKey
from pydantic import ValidationError

from baskd import identity
from baskd.agent.accounts import AccountStore, LoginFlow
from baskd.agent.app import AgentSettings, _google_client, _http_api
from baskd.agent.auth import Authenticator, RateLimiter, hash_secret
from baskd.app import PerUserCalendar, create_app
from baskd.connections.service import Access, ConnectionService
from baskd.connections.store import ConnectionStore, StoredConnection, StoredFlow
from baskd.connections.vault import TokenCipher, TokenUnreadable, generate_key
from baskd.errors import (
    ConnectFlowRejected,
    ConnectionsUnavailable,
    ProviderNotConnected,
    ProviderReconnectRequired,
    ProviderUnavailable,
)
from baskd.identity import (
    ActingUser,
    AssertionSigner,
    AssertionVerifier,
    InvalidAssertion,
    generate_keypair,
)
from baskd.oauth_client import DROPBOX, GOOGLE, OAuthCodeClient, OAuthFailure, new_secret
from baskd.providers.google import GoogleCalendarProvider
from baskd.security_log import security_event
from baskd.settings import Settings
from baskd.user_access import ConfiguredUserProviders
from baskd.workflow.composition import build_user_issues, build_user_storage
from baskd.workflow.controlled import FailingDocumentStorage, FailingIssueProvider
from tests.fake_oauth import DROPBOX_CLIENT, GOOGLE_CLIENT, REDIRECT, TRELLO_KEY, FakeProviders
from tests.level4 import PG_URL, Clock, database

USER = ActingUser("acct_1", "sess_1", "session")
NOW = datetime(2026, 12, 2, 12, 0, tzinfo=UTC)


@pytest.fixture(params=["sqlite", "postgres"])
def location(request: pytest.FixtureRequest, tmp_path: Path) -> str:
    if request.param == "postgres" and not PG_URL:
        pytest.skip("BASKD_AGENT_TEST_DATABASE_URL is not set")
    return database(request.param, tmp_path)


def user_settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "auth_mode": "user",
        "assertion_public_key": generate_keypair()[1],
        "token_encryption_keys": generate_key(),
        "db_path": ":memory:",
    }
    return Settings(_env_file=None, **(values | overrides))


class TestAssertion:
    def test_round_trip_and_claims(self) -> None:
        private, public = generate_keypair()
        token = AssertionSigner(private, ttl_seconds=30).sign(USER)
        assert AssertionVerifier(public).verify(token) == USER
        claims = jwt.decode(token, ECKey.import_key(public), algorithms=["ES256"]).claims
        assert claims["iss"] == "prepd-agent" and claims["aud"] == "baskd-api"
        assert claims["exp"] - claims["iat"] == 30 and len(claims["jti"]) == 32

    def test_key_material_is_checked(self) -> None:
        private, public = generate_keypair()
        with pytest.raises(ValueError, match="P-256 public key"):
            AssertionVerifier(private)
        with pytest.raises(ValueError, match="P-256 private key"):
            AssertionSigner(public)
        with pytest.raises(ValueError, match="not a PEM-encoded EC key"):
            AssertionVerifier("nonsense")
        with pytest.raises(ValueError, match="lifetime"):
            AssertionSigner(private, ttl_seconds=301)
        # A key pasted into an env var with literal "\n" still loads.
        assert AssertionVerifier(public.replace("\n", "\\n")).verify(
            AssertionSigner(private.replace("\n", "\\n")).sign(USER)
        )

    def test_rejects_long_lived_incomplete_and_foreign_assertions(self) -> None:
        private, public = generate_keypair()
        key = ECKey.import_key(private)
        verifier = AssertionVerifier(public)
        now = int(time.time())
        base = {"iss": "prepd-agent", "aud": "baskd-api", "sub": "a", "sid": "s", "amr": "session"}

        def signed(**claims: Any) -> str:
            body = base | {"iat": now, "exp": now + 60} | claims
            body = {k: v for k, v in body.items() if v is not None}
            return jwt.encode({"alg": "ES256"}, body, key, algorithms=["ES256"])

        assert verifier.verify(signed()).account_id == "a"
        for bad in (
            signed(exp=now + 3600),  # a day-long "short-lived" assertion
            signed(sid=None),
            signed(amr="root"),
            signed(sub=""),
            signed(aud="another-service"),
            signed(iss="someone-else"),
            signed(exp=None),
        ):
            with pytest.raises(InvalidAssertion):
                verifier.verify(bad)
        with pytest.raises(InvalidAssertion, match="missing"):
            verifier.verify(None)

    def test_keypair_command(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        target = tmp_path / "keys"
        assert identity.main([str(target)]) == 0
        private = target / "assertion-private.pem"
        assert private.stat().st_mode & 0o777 == 0o600
        out = capsys.readouterr().out
        assert "BASKD_AGENT_ASSERTION_PRIVATE_KEY" in out and "PRIVATE KEY" not in out
        token = AssertionSigner(private.read_text()).sign(USER)
        assert AssertionVerifier((target / "assertion-public.pem").read_text()).verify(token)
        assert identity.main([str(target)]) == 1  # never overwrites a key in use
        assert identity.main([]) == 2


class TestVault:
    def test_encrypts_rotates_and_refuses_foreign_ciphertext(self) -> None:
        old, new = generate_key(), generate_key()
        ciphertext = TokenCipher(old).encrypt("refresh-token")
        assert "refresh-token" not in ciphertext
        both = TokenCipher(f"{new}, {old}")
        assert both.decrypt(ciphertext) == "refresh-token"
        rotated = both.rotate(ciphertext)
        assert TokenCipher(new).decrypt(rotated) == "refresh-token"
        with pytest.raises(TokenUnreadable):
            TokenCipher(new).decrypt(ciphertext)
        with pytest.raises(TokenUnreadable):
            TokenCipher(new).decrypt("plaintext-by-mistake")

    def test_bad_keys_fail_at_startup(self) -> None:
        with pytest.raises(ValueError, match="at least one"):
            TokenCipher(" , ")
        with pytest.raises(ValueError, match="Fernet"):
            TokenCipher("too-short")


class TestSecurityLog:
    def test_only_known_short_fields(self, caplog: pytest.LogCaptureFixture) -> None:
        caplog.set_level("INFO", logger="baskd.security")
        with pytest.raises(ValueError, match="cannot carry"):
            security_event("x", "success", token="secret")
        security_event("x", "denied", "acct_1", reason="r" * 500, count=3, provider=None)
        entry = json.loads(caplog.records[-1].getMessage())
        assert entry == {
            "event": "security",
            "action": "x",
            "outcome": "denied",
            "actor": "acct_1",
            "reason": "r" * 120,
            "count": 3,
        }
        assert caplog.records[-1].levelname == "WARNING"


class TestRateLimiter:
    def test_sliding_window_per_key(self) -> None:
        now = [0.0]
        limiter = RateLimiter(2, window=60, clock=lambda: now[0])
        assert limiter.check("a") is None and limiter.check("a") is None
        assert limiter.check("a") == 61
        assert limiter.check("b") is None
        now[0] = 30.0
        assert limiter.check("a") == 31
        now[0] = 60.0
        assert limiter.check("a") is None


class TestAccountStore:
    def test_identity_maps_to_one_stable_account(self, location: str) -> None:
        store, subject = AccountStore(location), uuid.uuid4().hex
        first, created = store.account_for_identity("iss", subject, "a@x.test", NOW)
        again, created_again = store.account_for_identity("iss", subject, "new@x.test", NOW)
        other, _ = store.account_for_identity("other-iss", subject, "a@x.test", NOW)
        assert (created, created_again) == (True, False)
        assert first.id == again.id and again.email == "new@x.test"
        assert other.id != first.id  # same subject at another issuer, same email: not merged
        assert store.account("acct_missing") is None
        store.set_disabled(first.id, True)
        assert AccountStore(location).account(first.id).disabled is True  # type: ignore[union-attr]

    def test_sessions_and_tokens_survive_a_restart_and_are_account_scoped(
        self, location: str
    ) -> None:
        store = AccountStore(location)
        alice, _ = store.account_for_identity("iss", uuid.uuid4().hex, "a@x.test", NOW)
        bob, _ = store.account_for_identity("iss", uuid.uuid4().hex, "b@x.test", NOW)
        secret = uuid.uuid4().hex
        session = store.create_session(
            alice.id, hash_secret(secret), "laptop", NOW + timedelta(days=1), NOW
        )
        token = store.create_token(
            alice.id, hash_secret("t" + secret), "ci", ("chat",), NOW + timedelta(days=1), NOW
        )

        reopened = AccountStore(location)
        found = reopened.session_by_hash(hash_secret(secret))
        assert found is not None and (found.id, found.account_id, found.name) == (
            session,
            alice.id,
            "laptop",
        )
        assert [s.id for s in reopened.sessions(alice.id)] == [session]
        assert reopened.sessions(bob.id) == [] and reopened.tokens(bob.id) == []
        assert not reopened.revoke_session(bob.id, session, NOW)
        assert not reopened.revoke_token(bob.id, token, NOW)
        reopened.touch_token(token, NOW)
        stored = reopened.token_by_hash(hash_secret("t" + secret))
        assert stored is not None and stored.scopes == ("chat",) and stored.last_used_at == NOW
        assert reopened.revoke_token(alice.id, token, NOW)
        assert not reopened.revoke_token(alice.id, token, NOW)
        assert reopened.revoke_all_sessions(alice.id, NOW) == 1
        assert reopened.sessions(alice.id) == []
        assert reopened.session_by_hash(hash_secret(secret)).revoked_at == NOW  # type: ignore[union-attr]
        assert reopened.session_by_hash("no-such-hash") is None
        assert reopened.token_by_hash("no-such-hash") is None

    def test_login_flow_is_single_use(self, location: str) -> None:
        store, state = AccountStore(location), hash_secret(uuid.uuid4().hex)
        store.add_login_flow(state, LoginFlow("challenge", "nonce", "verifier", NOW), NOW)
        taken = AccountStore(location).take_login_flow(state)
        assert taken == LoginFlow("challenge", "nonce", "verifier", NOW)
        assert store.take_login_flow(state) is None

    def test_authenticator_with_a_moving_clock(self) -> None:
        store, clock = AccountStore(), Clock()
        account, _ = store.account_for_identity("iss", "sub", "a@x.test", clock.now)
        secret = "prepd_s_" + "s" * 43
        sid = store.create_session(
            account.id, hash_secret(secret), "x", clock.now + timedelta(days=30), clock.now
        )
        auth = Authenticator(store, {}, idle_timeout=timedelta(days=14), clock=clock)
        assert auth.authenticate(f"Bearer {secret}").credential_id == sid
        clock.now += timedelta(days=10)
        assert auth.authenticate(f"bearer {secret}").kind == "session"  # use resets idleness
        clock.now += timedelta(days=10)
        assert auth.authenticate(f"Bearer {secret}").allows("approve")
        clock.now += timedelta(days=11)  # past the absolute lifetime
        from baskd.agent.auth import AuthError

        with pytest.raises(AuthError) as refused:
            auth.authenticate(f"Bearer {secret}")
        assert refused.value.status == 401


def connection(account: str, **overrides: Any) -> StoredConnection:
    fields: dict[str, Any] = {
        "account_id": account,
        "provider": "google",
        "status": "connected",
        "external_id": "sub-1",
        "external_label": "a@x.test",
        "scopes": "openid",
        "access_token": "enc-access",
        "refresh_token": "enc-refresh",
        "expires_at": NOW + timedelta(hours=1),
    }
    return StoredConnection(**(fields | overrides))


class TestConnectionStore:
    def test_connections_survive_a_restart_and_are_account_scoped(self, location: str) -> None:
        store, alice, bob = ConnectionStore(location), uuid.uuid4().hex, uuid.uuid4().hex
        store.put(connection(alice), NOW)
        store.put(connection(alice, provider="trello", refresh_token=None, expires_at=None), NOW)

        reopened = ConnectionStore(location)
        found = reopened.get(alice, "google")
        assert found is not None
        assert (found.access_token, found.expires_at, found.version) == (
            "enc-access",
            NOW + timedelta(hours=1),
            1,
        )
        assert [c.provider for c in reopened.list(alice)] == ["google", "trello"]
        assert reopened.get(bob, "google") is None and reopened.list(bob) == []
        assert not reopened.delete(bob, "google")
        reopened.mark(bob, "google", "needs_attention", "x", NOW)
        assert reopened.get(alice, "google").status == "connected"  # type: ignore[union-attr]

        reopened.update_settings(alice, "trello", {"list_id": "L"}, NOW)
        reopened.mark(alice, "trello", "needs_attention", "pick a list", NOW)
        trello = store.get(alice, "trello")
        assert trello is not None
        assert (trello.settings, trello.status, trello.detail, trello.version) == (
            {"list_id": "L"},
            "needs_attention",
            "pick a list",
            3,
        )
        store.put(connection(alice, access_token="second"), NOW)  # reconnect replaces
        assert store.get(alice, "google").access_token == "second"  # type: ignore[union-attr]
        assert store.delete(alice, "google") and store.get(alice, "google") is None

    def test_flow_is_single_use_and_old_ones_are_swept(self, location: str) -> None:
        store = ConnectionStore(location)
        state, stale = uuid.uuid4().hex, uuid.uuid4().hex
        flow = StoredFlow("acct", "sess", "google", "enc-verifier", NOW + timedelta(minutes=10))
        expired = StoredFlow("acct", "sess", "google", "v", NOW - timedelta(minutes=1))
        store.add_flow(stale, expired, NOW - timedelta(minutes=11))
        store.add_flow(state, flow, NOW)
        assert store.take_flow(stale) is None  # swept when the next flow started
        assert ConnectionStore(location).take_flow(state) == flow
        assert store.take_flow(state) is None


class TestOAuthClient:
    def client(self, fake: FakeProviders, provider: Any = GOOGLE) -> OAuthCodeClient:
        return OAuthCodeClient(provider, *GOOGLE_CLIENT, REDIRECT, mount=fake.mount)

    def test_wrong_client_secret_and_wrong_verifier_are_refused_without_details(self) -> None:
        fake = FakeProviders()
        good = self.client(fake)
        state, verifier = new_secret(), new_secret()
        back = fake.browser(
            good.authorization_url(scope="openid", state=state, code_verifier=verifier)
        )
        assert back["state"] == state

        impostor = OAuthCodeClient(GOOGLE, GOOGLE_CLIENT[0], "wrong", REDIRECT, mount=fake.mount)
        with pytest.raises(OAuthFailure) as refused:
            impostor.exchange(back["code"], verifier)
        assert refused.value.error == "invalid_client"
        with pytest.raises(OAuthFailure) as mismatch:
            good.exchange(back["code"], new_secret())  # PKCE: not the verifier that started it
        assert mismatch.value.error == "invalid_grant" and "SECRET" not in str(mismatch.value)
        token = good.exchange(back["code"], verifier)
        assert good.verify_id_token(token["id_token"])["sub"] == "google-sub-alice"

    def test_unreachable_and_malformed_answers(self) -> None:
        fake = FakeProviders()
        client = self.client(fake)
        fake.down = True
        with pytest.raises(OAuthFailure) as down:
            client.refresh("r")
        assert down.value.unreachable
        with pytest.raises(OAuthFailure) as no_keys:
            client.verify_id_token("a.b.c")
        assert no_keys.value.unreachable
        fake.down = False

        class Odd(FakeProviders):
            def send(self, request: Any, **kwargs: Any) -> requests.Response:  # type: ignore[override]
                response = requests.Response()
                response.status_code = 200
                response._content = b'{"keys": "nope"}' if "certs" in request.url else b"{}"
                response.request = request
                return response

        odd = self.client(Odd())
        with pytest.raises(OAuthFailure, match="invalid_response"):
            odd.exchange("c", "v")
        with pytest.raises(OAuthFailure, match="invalid_response"):
            odd.verify_id_token("a.b.c")
        with pytest.raises(OAuthFailure, match="id_token_unsupported"):
            self.client(fake, DROPBOX).verify_id_token("a.b.c")
        with pytest.raises(OAuthFailure, match="invalid_id_token"):
            client.verify_id_token("a.b.c")

    def test_key_set_is_cached_and_refetched_for_an_unknown_key(self) -> None:
        fake = FakeProviders()
        client = self.client(fake)
        client.verify_id_token(fake.id_token("alice"))
        client.verify_id_token(fake.id_token("alice"))
        assert [c for c in fake.calls if "certs" in c[1]] == [
            ("GET", "www.googleapis.com/oauth2/v3/certs")
        ]
        rotated = FakeProviders()  # the provider rotated its signing key
        fake.rsa = rotated.rsa
        assert client.verify_id_token(fake.id_token("alice"))["email"] == "alice@example.test"
        assert len([c for c in fake.calls if "certs" in c[1]]) == 2


class TestConnectionServiceEdges:
    def service(self, fake: FakeProviders, **kwargs: Any) -> ConnectionService:
        return ConnectionService(
            ConnectionStore(),
            TokenCipher(generate_key()),
            http=fake.session,
            **kwargs,
        )

    def test_unconfigured_providers_are_reported_not_guessed(self) -> None:
        service = self.service(FakeProviders())
        assert [(v.provider, v.status, v.available) for v in service.views("acct")] == [
            ("google", "not_connected", False),
            ("dropbox", "not_connected", False),
            ("trello", "not_connected", False),
        ]
        for provider in ("google", "dropbox", "trello", "onedrive"):
            with pytest.raises(ConnectionsUnavailable):
                service.start(USER, provider)
        with pytest.raises(ProviderNotConnected):
            service.choose_trello_list(USER, "a" * 24)
        with pytest.raises(ProviderNotConnected):
            service.access("acct", "google")
        assert service.disconnect(USER, "google") == (False, False)

    def test_trello_outage_and_archived_list(self) -> None:
        fake = FakeProviders()
        service = self.service(fake, trello_api_key=TRELLO_KEY)
        token = fake.trello_token("alice")
        state = service.start(USER, "trello").state
        fake.down = True
        with pytest.raises(ProviderUnavailable):
            service.complete(USER, "trello", state, token=token)
        fake.down = False
        state = service.start(USER, "trello").state
        assert service.complete(USER, "trello", state, token=token).status == "needs_attention"
        with pytest.raises(ConnectFlowRejected, match="not a Trello list id"):
            service.choose_trello_list(USER, "nope")
        with pytest.raises(ProviderReconnectRequired, match="choose the Trello list"):
            service.access(USER.account_id, "trello")

    def test_missing_code_and_expired_access_without_refresh_token(self) -> None:
        fake, clock = FakeProviders(), Clock()
        store = ConnectionStore()
        cipher = TokenCipher(generate_key())
        service = ConnectionService(
            store,
            cipher,
            google=OAuthCodeClient(GOOGLE, *GOOGLE_CLIENT, REDIRECT, mount=fake.mount),
            dropbox=OAuthCodeClient(DROPBOX, *DROPBOX_CLIENT, REDIRECT, mount=fake.mount),
            http=fake.session,
            clock=clock,
        )
        state = service.start(USER, "google").state
        with pytest.raises(ConnectFlowRejected, match="code is missing"):
            service.complete(USER, "google", state)
        store.put(
            connection(
                USER.account_id,
                access_token=cipher.encrypt("a"),
                refresh_token=None,
                expires_at=clock.now - timedelta(minutes=1),
            ),
            clock.now,
        )
        with pytest.raises(ProviderReconnectRequired, match="its access expired"):
            service.access(USER.account_id, "google")
        assert service.views(USER.account_id)[0].status == "needs_attention"


class TestSettingsAndWiring:
    def test_user_mode_needs_its_keys_and_complete_client_pairs(self) -> None:
        with pytest.raises(ValidationError) as info:
            Settings(_env_file=None, auth_mode="user", google_oauth_client_id="id")
        message = str(info.value)
        assert "BASKD_ASSERTION_PUBLIC_KEY" in message
        assert "BASKD_TOKEN_ENCRYPTION_KEYS" in message
        assert "both halves of BASKD_GOOGLE_OAUTH_CLIENT_*" in message
        assert Settings(_env_file=None, token_encryption_keys=" ").token_encryption_keys is None

    def test_user_mode_does_not_ask_for_or_load_the_shared_accounts(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        for name in ("DROPBOX_REFRESH_TOKEN", "TRELLO_TOKEN", "BASKD_GOOGLE_CREDENTIALS_JSON"):
            monkeypatch.delenv(name, raising=False)
        settings = user_settings(
            provider="google",
            workflow_storage="team3",
            workflow_issues="team4",
            google_oauth_client_id="id",
            google_oauth_client_secret="secret",
            dropbox_app_key="key",
            dropbox_app_secret="secret",
            trello_api_key="k",
            database_url=str(tmp_path / "c.sqlite3"),
        )
        assert settings.connections_location() == str(tmp_path / "c.sqlite3")
        app = create_app(settings=settings)
        assert app.state.storage is None and app.state.issues is None
        assert not hasattr(app.state, "meeting_prep")
        assert app.state.provider.name == "per-user:google"
        service = app.state.user_access.connections
        assert all(service.available(p) for p in ("google", "dropbox", "trello"))
        client = TestClient(app)
        assert client.get("/health").status_code == 200
        assert (
            client.get(
                "/events", params={"from": "2027-01-01T00:00:00Z", "to": "2027-01-02T00:00:00Z"}
            ).status_code
            == 401
        )
        with pytest.raises(RuntimeError, match="no shared calendar"):
            PerUserCalendar("google").list_events(None)

    def test_shared_mode_has_no_connection_routes_and_ignores_assertions(self) -> None:
        client = TestClient(create_app(settings=Settings(_env_file=None)))
        response = client.get("/connections", headers={"X-Prepd-User-Assertion": "anything"})
        assert response.status_code == 501
        assert response.json()["error"]["code"] == "connections_unavailable"
        assert (
            client.get(
                "/events", params={"from": "2027-01-01T00:00:00Z", "to": "2027-01-02T00:00:00Z"}
            ).status_code
            == 200
        )

    def test_agent_wiring_builds_the_signer_and_google_client_from_settings(self) -> None:
        private, public = generate_keypair()
        settings = AgentSettings(  # type: ignore[call-arg]
            _env_file=None,
            assertion_private_key=private,
            google_client_id="id",
            google_client_secret="secret",
            api_audience="https://api.example",
        )
        google = _google_client(settings)
        assert google is not None and google.redirect_uri == "http://127.0.0.1:8765/callback"
        assert _google_client(AgentSettings(_env_file=None)) is None  # type: ignore[call-arg]
        api = _http_api(settings).for_user(USER)
        assert api._signer is not None
        assert AssertionVerifier(public).verify(api._signer.sign(USER)) == USER
        assert _http_api(AgentSettings(_env_file=None))._signer is None  # type: ignore[call-arg]


class TestPerUserProviders:
    """The real implementations get the user's token and nothing from the environment."""

    def access(self, provider: str, **settings: Any) -> Access:
        return Access("acct_1", provider, f"user-token-{provider}", settings)

    def test_google_calendar_is_built_from_the_users_access_token(self) -> None:
        providers = ConfiguredUserProviders(user_settings(provider="google"))
        calendar = providers.calendar(self.access("google"))
        assert isinstance(calendar, GoogleCalendarProvider)
        assert calendar._calendar_id == "primary"
        assert calendar._credentials.token == "user-token-google"
        assert calendar._credentials.refresh_token is None  # renewal is not the SDK's job

    @pytest.mark.parametrize("team", ["team3", "team1"])
    def test_dropbox_storage_is_built_from_the_users_access_token(
        self, team: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("DROPBOX_REFRESH_TOKEN", "the-developers-shared-token")
        monkeypatch.setenv("DROPBOX_APP_KEY", "shared-key")
        monkeypatch.setenv("DROPBOX_APP_SECRET", "shared-secret")
        providers = ConfiguredUserProviders(user_settings(workflow_storage=team))
        storage = providers.storage(self.access("dropbox"))
        sdk = storage._client.dbx if team == "team3" else storage._backend._client  # type: ignore[attr-defined]
        assert sdk._oauth2_access_token == "user-token-dropbox"
        assert sdk._oauth2_refresh_token is None  # not the shared account from the environment
        assert sdk._max_retries_on_error == 0

    def test_trello_issues_are_built_from_the_users_token_and_list(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("TRELLO_TOKEN", "the-developers-shared-token")
        providers = ConfiguredUserProviders(
            user_settings(workflow_issues="team4", trello_api_key="app-key")
        )
        issues = providers.issues(self.access("trello", list_id="L1"))
        assert (issues._api_key, issues._token, issues._list_id) == (  # type: ignore[attr-defined]
            "app-key",
            "user-token-trello",
            "L1",
        )
        # Nothing chosen yet: an empty list id fails the call; it never reads TRELLO_LIST_ID.
        unset = providers.issues(self.access("trello"))
        assert unset._list_id == ""  # type: ignore[attr-defined]

    def test_memory_and_failing_choices(self) -> None:
        memory = ConfiguredUserProviders(user_settings())
        a, b = self.access("google"), Access("acct_2", "google", "t", {})
        assert memory.calendar(a) is memory.calendar(a)
        assert memory.calendar(a) is not memory.calendar(b)
        assert memory.storage(a) is not memory.storage(b)
        assert memory.issues(a) is not memory.issues(b)
        failing = ConfiguredUserProviders(
            user_settings(workflow_storage="failing", workflow_issues="failing")
        )
        assert isinstance(failing.storage(a), FailingDocumentStorage)
        assert isinstance(failing.issues(a), FailingIssueProvider)
        with pytest.raises(ValueError, match="not built from a user's token"):
            build_user_storage(user_settings(), "t")
        with pytest.raises(ValueError, match="not built from a user's token"):
            build_user_issues(user_settings(), api_key="k", token="t", list_id="l")
