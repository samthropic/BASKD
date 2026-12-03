"""Each user's provider connections: connect, use, refresh, inspect and disconnect.

Three providers, each with the flow it supports:

* ``google`` (Calendar) and ``dropbox``: OAuth 2.0 authorization code with PKCE. The user's
  browser returns ``code`` and ``state`` to the ``prepd`` client on a loopback address, and
  the client sends them here inside its signed-in session.
* ``trello``: Trello's token flow. The user authorizes the app on trello.com and pastes the
  token Trello shows; then picks the list prep issues go to.

Rules this module enforces:

* A flow belongs to the account *and* the session that started it. ``state`` is stored as a
  hash, expires after ten minutes, and is deleted on first use, right or wrong.
* Tokens are encrypted before they are stored (:mod:`.vault`) and decrypted only to make a
  provider call. They never appear in a return value of ``views``/``complete``, or in a log.
* :meth:`ConnectionService.access` is the only way to get a usable token, it always takes an
  account id, and it raises instead of substituting anything: no shared account, no other
  user's connection.
* Disconnect deletes the stored credentials first (new work stops even if the provider is
  down), then asks the provider to revoke them.

What it cannot do: it cannot notice that a user revoked access at the provider until the
next call or refresh fails, and its refresh lock is per process (two instances may refresh
the same connection at once; the version check keeps the stored result consistent).
"""

from __future__ import annotations

import hashlib
import logging
import re
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import requests

from baskd.connections.store import ConnectionStore, StoredConnection, StoredFlow
from baskd.connections.vault import TokenCipher, TokenUnreadable
from baskd.errors import (
    ConnectFlowRejected,
    ConnectionsUnavailable,
    ProviderNotConnected,
    ProviderReconnectRequired,
    ProviderUnavailable,
    SessionRequired,
)
from baskd.identity import ActingUser
from baskd.oauth_client import OAuthCodeClient, OAuthFailure, new_secret
from baskd.security_log import security_event

logger = logging.getLogger(__name__)

PROVIDERS = ("google", "dropbox", "trello")
#: Which connection each meeting-prep workflow step uses.
STEP_PROVIDER = {"create_event": "google", "save_agenda": "dropbox", "create_issue": "trello"}

#: Narrowest scopes that do the job: read/write events (no calendar management); the email
#: address only names the connected account for the user.
GOOGLE_SCOPES = "openid email https://www.googleapis.com/auth/calendar.events"
GOOGLE_CALENDAR_SCOPE = "https://www.googleapis.com/auth/calendar.events"
DROPBOX_SCOPES = "account_info.read files.metadata.read files.content.read files.content.write"
#: Trello's only write scope; ``account`` (email, settings) is not requested.
TRELLO_SCOPES = "read,write"
TRELLO_TOKEN_DAYS = 30

GOOGLE_REVOKE_URL = "https://oauth2.googleapis.com/revoke"
DROPBOX_ACCOUNT_URL = "https://api.dropboxapi.com/2/users/get_current_account"
DROPBOX_REVOKE_URL = "https://api.dropboxapi.com/2/auth/token/revoke"
TRELLO_AUTHORIZE_URL = "https://trello.com/1/authorize"
TRELLO_API = "https://api.trello.com/1"

FLOW_TTL = timedelta(minutes=10)
#: Refresh this long before the access token expires, so a request never starts with one
#: that dies mid-way.
REFRESH_MARGIN = timedelta(seconds=90)
_TIMEOUT = 10.0
_TRELLO_TOKEN = re.compile(r"[A-Za-z0-9]{32,256}")
_TRELLO_ID = re.compile(r"[0-9a-f]{24}")
_MAX_CHOICES = 50
#: Refresh refusals that mean "this grant is gone", as opposed to "try again later".
_GRANT_GONE = frozenset({"invalid_grant", "invalid_client", "unauthorized_client"})


@dataclass(frozen=True)
class ConnectionView:
    """What a user may see about one of their connections. Never a token."""

    provider: str
    #: ``connected``, ``needs_attention`` or ``not_connected``.
    status: str
    #: Whether this deployment can connect the provider at all.
    available: bool
    account: str | None = None
    scopes: list[str] = field(default_factory=list)
    expires_at: datetime | None = None
    connected_at: datetime | None = None
    detail: str = ""
    settings: dict[str, Any] = field(default_factory=dict)
    #: Trello only, right after connecting: the lists the user can choose from.
    choices: list[dict[str, str]] = field(default_factory=list)


@dataclass(frozen=True)
class Access:
    """A usable credential for one provider call, for exactly one account."""

    account_id: str
    provider: str
    token: str
    settings: dict[str, Any]


@dataclass(frozen=True)
class FlowStart:
    provider: str
    #: ``code``: the browser comes back with ``code`` and ``state``. ``token``: the user
    #: pastes the token the provider shows.
    kind: str
    authorization_url: str
    state: str
    redirect_uri: str | None


class ConnectionService:
    def __init__(
        self,
        store: ConnectionStore,
        cipher: TokenCipher,
        *,
        google: OAuthCodeClient | None = None,
        dropbox: OAuthCodeClient | None = None,
        trello_api_key: str | None = None,
        http: Callable[[], requests.Session] = requests.Session,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._store = store
        self._cipher = cipher
        self._oauth = {"google": google, "dropbox": dropbox}
        self._trello_key = trello_api_key
        self._http = http
        self._clock = clock
        self._locks: dict[tuple[str, str], threading.Lock] = {}
        self._locks_guard = threading.Lock()

    # -- what the user sees ---------------------------------------------------------------

    def available(self, provider: str) -> bool:
        if provider == "trello":
            return bool(self._trello_key)
        return self._oauth.get(provider) is not None

    def views(self, account_id: str) -> list[ConnectionView]:
        """All three providers, connected or not, for this account only."""
        stored = {c.provider: c for c in self._store.list(account_id)}
        return [self._view(provider, stored.get(provider)) for provider in PROVIDERS]

    # -- connecting -----------------------------------------------------------------------

    def start(self, user: ActingUser, provider: str) -> FlowStart:
        """Begin a flow for ``user``; the returned ``state`` only works for their session."""
        self._require_session(user, "connection.start", provider)
        self._require_available(provider)
        state, verifier = new_secret(), new_secret()
        now = self._clock()
        self._store.add_flow(
            _hash(state),
            StoredFlow(
                account_id=user.account_id,
                credential_id=user.credential_id,
                provider=provider,
                code_verifier=self._cipher.encrypt(verifier),
                expires_at=now + FLOW_TTL,
            ),
            now,
        )
        security_event(
            "connection.start", "success", user.account_id, provider=provider, kind=user.kind
        )
        if provider == "trello":
            url = (
                f"{TRELLO_AUTHORIZE_URL}?expiration={TRELLO_TOKEN_DAYS}days&name=Prepd"
                f"&scope={TRELLO_SCOPES}&response_type=token&key={self._trello_key}"
            )
            return FlowStart(provider, "token", url, state, None)
        client = self._client(provider)
        if provider == "google":
            # offline + consent: Google only returns a refresh token on a consent screen.
            url = client.authorization_url(
                scope=GOOGLE_SCOPES,
                state=state,
                code_verifier=verifier,
                access_type="offline",
                prompt="consent",
            )
        else:
            url = client.authorization_url(
                scope=DROPBOX_SCOPES,
                state=state,
                code_verifier=verifier,
                token_access_type="offline",
            )
        return FlowStart(provider, "code", url, state, client.redirect_uri)

    def complete(
        self,
        user: ActingUser,
        provider: str,
        state: str,
        *,
        code: str | None = None,
        token: str | None = None,
    ) -> ConnectionView:
        """Finish a flow. On any refusal nothing is stored and the ``state`` is spent."""
        self._require_session(user, "connection.complete", provider)
        self._require_available(provider)
        flow = self._store.take_flow(_hash(state))
        ours = (
            flow is not None
            and flow.account_id == user.account_id
            and flow.credential_id == user.credential_id
            and flow.provider == provider
            and flow.expires_at > self._clock()
        )
        if flow is None or not ours:
            security_event(
                "connection.complete",
                "denied",
                user.account_id,
                provider=provider,
                reason="state_mismatch",
            )
            raise ConnectFlowRejected(
                "oauth_state_mismatch",
                "This connect request is unknown, expired, already used, or was started by "
                f"another session. Run `prepd connect {provider}` again",
            )
        try:
            if provider == "trello":
                connection, choices = self._trello_connection(user.account_id, token or "")
            elif provider == "google":
                verifier = self._cipher.decrypt(flow.code_verifier)
                connection = self._google_connection(user.account_id, code or "", verifier)
                choices = []
            else:
                verifier = self._cipher.decrypt(flow.code_verifier)
                connection = self._dropbox_connection(user.account_id, code or "", verifier)
                choices = []
        except ConnectFlowRejected as error:
            security_event(
                "connection.complete",
                "denied",
                user.account_id,
                provider=provider,
                reason=error.code,
            )
            raise
        self._store.put(connection, self._clock())
        security_event("connection.complete", "success", user.account_id, provider=provider)
        stored = self._store.get(user.account_id, provider)
        view = self._view(provider, stored)
        return view if not choices else _with_choices(view, choices)

    def choose_trello_list(self, user: ActingUser, list_id: str) -> ConnectionView:
        """Set the list prep issues are created in. The user's own token must be able to read it."""
        self._require_session(user, "connection.configure", "trello")
        connection = self._store.get(user.account_id, "trello")
        if connection is None:
            raise ProviderNotConnected(["trello"])
        if not _TRELLO_ID.fullmatch(list_id):
            raise ConnectFlowRejected("invalid_list", "That is not a Trello list id")
        token = self._decrypt(connection, connection.access_token)
        response = self._trello("GET", f"/lists/{list_id}?fields=name,closed", token)
        if response.status_code in (401, 403, 404) or response.status_code == 400:
            raise ConnectFlowRejected(
                "invalid_list", "That Trello list does not exist or this account cannot use it"
            )
        body = _json(response)
        if body.get("closed"):
            raise ConnectFlowRejected("invalid_list", "That Trello list is archived")
        settings = {"list_id": list_id, "list_name": str(body.get("name", ""))[:200]}
        now = self._clock()
        self._store.update_settings(user.account_id, "trello", settings, now)
        self._store.mark(user.account_id, "trello", "connected", "", now)
        security_event("connection.configure", "success", user.account_id, provider="trello")
        return self._view("trello", self._store.get(user.account_id, "trello"))

    # -- disconnecting --------------------------------------------------------------------

    def disconnect(self, user: ActingUser, provider: str) -> tuple[bool, bool]:
        """Delete the stored credentials, then revoke them at the provider.

        Returns ``(removed, revoked)``. ``revoked`` False means the provider did not confirm:
        the user should also remove Prepd in the provider's own security settings.
        """
        self._require_session(user, "connection.disconnect", provider)
        connection = self._store.get(user.account_id, provider)
        if connection is None:
            return False, False
        self._store.delete(user.account_id, provider)
        try:
            revoked = self._revoke(connection)
        except (requests.RequestException, OAuthFailure, TokenUnreadable, ProviderUnavailable):
            revoked = False
        security_event(
            "connection.disconnect",
            "success" if revoked else "failure",
            user.account_id,
            provider=provider,
            reason=None if revoked else "revoke_unconfirmed",
        )
        return True, revoked

    # -- using a connection ---------------------------------------------------------------

    def missing(self, account_id: str, providers: tuple[str, ...]) -> list[str]:
        """Which of ``providers`` this account has not connected at all."""
        have = {c.provider for c in self._store.list(account_id)}
        return [p for p in providers if p not in have]

    def access(self, account_id: str, provider: str) -> Access:
        """A valid token of ``account_id`` for ``provider``, refreshed if it is about to expire.

        Raises :class:`ProviderNotConnected` or :class:`ProviderReconnectRequired`; never
        falls back to any other credential.
        """
        connection = self._store.get(account_id, provider)
        if connection is None:
            raise ProviderNotConnected([provider])
        if connection.status != "connected":
            raise ProviderReconnectRequired(provider, connection.detail)
        now = self._clock()
        if provider == "trello":
            if connection.expires_at is not None and connection.expires_at <= now:
                self.needs_attention(account_id, provider, "the Trello token expired")
                raise ProviderReconnectRequired(provider, "the Trello token expired")
            return self._access(connection)
        if connection.expires_at is None or connection.expires_at - now > REFRESH_MARGIN:
            return self._access(connection)
        return self._refresh(account_id, provider)

    def needs_attention(self, account_id: str, provider: str, detail: str) -> None:
        """Record that the provider refused this connection; the user must reconnect."""
        self._store.mark(account_id, provider, "needs_attention", detail, self._clock())
        security_event(
            "connection.needs_attention", "failure", account_id, provider=provider, reason=detail
        )

    # -- internals ------------------------------------------------------------------------

    def _refresh(self, account_id: str, provider: str) -> Access:
        with self._lock_for(account_id, provider):
            connection = self._store.get(account_id, provider)  # someone may have refreshed
            if connection is None:
                raise ProviderNotConnected([provider])
            now = self._clock()
            if connection.status != "connected":
                raise ProviderReconnectRequired(provider, connection.detail)
            if connection.expires_at is None or connection.expires_at - now > REFRESH_MARGIN:
                return self._access(connection)
            if not connection.refresh_token:
                self.needs_attention(account_id, provider, "its access expired")
                raise ProviderReconnectRequired(provider, "its access expired")
            refresh_token = self._decrypt(connection, connection.refresh_token)
            try:
                token = self._client(provider).refresh(refresh_token)
            except OAuthFailure as error:
                if error.error in _GRANT_GONE:
                    detail = "access was revoked or expired at the provider"
                    self.needs_attention(account_id, provider, detail)
                    raise ProviderReconnectRequired(provider, detail) from None
                security_event(
                    "connection.refresh",
                    "failure",
                    account_id,
                    provider=provider,
                    reason=error.error,
                )
                raise ProviderUnavailable(
                    f"Could not renew access to {provider}; try again shortly"
                ) from None
            # A provider that rotates refresh tokens sends the replacement here; the old one
            # may already be dead, so it must be saved before this call returns.
            replacement = token.get("refresh_token") or refresh_token
            saved = self._store.replace_tokens(
                account_id,
                provider,
                connection.version,
                access_token=self._cipher.encrypt(str(token["access_token"])),
                refresh_token=self._cipher.encrypt(str(replacement)),
                expires_at=_expiry(token, now),
                now=now,
            )
            security_event(
                "connection.refresh",
                "success",
                account_id,
                provider=provider,
                reason="saved" if saved else "superseded",
            )
            current = self._store.get(account_id, provider)
            if current is None:  # disconnected while we were refreshing
                raise ProviderNotConnected([provider])
            if current.status != "connected":
                raise ProviderReconnectRequired(provider, current.detail)
            return self._access(current)

    def _access(self, connection: StoredConnection) -> Access:
        return Access(
            account_id=connection.account_id,
            provider=connection.provider,
            token=self._decrypt(connection, connection.access_token),
            settings=dict(connection.settings),
        )

    def _decrypt(self, connection: StoredConnection, ciphertext: str) -> str:
        try:
            return self._cipher.decrypt(ciphertext)
        except TokenUnreadable:
            detail = "its stored credentials can no longer be read"
            self.needs_attention(connection.account_id, connection.provider, detail)
            raise ProviderReconnectRequired(connection.provider, detail) from None

    def _google_connection(self, account_id: str, code: str, verifier: str) -> StoredConnection:
        client = self._client("google")
        token = self._exchange(client, code, verifier)
        granted = str(token.get("scope", "")).split()
        if GOOGLE_CALENDAR_SCOPE not in granted or not token.get("refresh_token"):
            # The user unticked calendar access on Google's consent screen, or Google gave no
            # way to renew. Do not keep a connection that cannot work.
            self._best_effort(lambda: self._revoke_google(str(token["access_token"])))
            raise ConnectFlowRejected(
                "scope_not_granted",
                "Google did not grant calendar access. Run `prepd connect google` again and "
                "leave the calendar permission ticked",
            )
        try:
            claims = client.verify_id_token(str(token.get("id_token", "")))
        except OAuthFailure as error:
            raise _exchange_failed(error) from None
        now = self._clock()
        return StoredConnection(
            account_id=account_id,
            provider="google",
            status="connected",
            external_id=str(claims["sub"]),
            external_label=str(claims.get("email") or claims["sub"])[:320],
            scopes=" ".join(granted),
            access_token=self._cipher.encrypt(str(token["access_token"])),
            refresh_token=self._cipher.encrypt(str(token["refresh_token"])),
            expires_at=_expiry(token, now),
        )

    def _dropbox_connection(self, account_id: str, code: str, verifier: str) -> StoredConnection:
        token = self._exchange(self._client("dropbox"), code, verifier)
        if not token.get("refresh_token"):
            raise ConnectFlowRejected(
                "oauth_exchange_failed", "Dropbox did not return a way to renew access"
            )
        access = str(token["access_token"])
        label = str(token.get("account_id", "dropbox account"))
        try:
            response = self._http().post(
                DROPBOX_ACCOUNT_URL, headers={"Authorization": f"Bearer {access}"}, timeout=_TIMEOUT
            )
            if response.ok:
                label = str(_json(response).get("email") or label)
        except requests.RequestException:
            pass  # the label is a convenience; the connection itself is fine
        now = self._clock()
        return StoredConnection(
            account_id=account_id,
            provider="dropbox",
            status="connected",
            external_id=str(token.get("account_id", "")),
            external_label=label[:320],
            scopes=str(token.get("scope", DROPBOX_SCOPES)),
            access_token=self._cipher.encrypt(access),
            refresh_token=self._cipher.encrypt(str(token["refresh_token"])),
            expires_at=_expiry(token, now),
        )

    def _trello_connection(
        self, account_id: str, token: str
    ) -> tuple[StoredConnection, list[dict[str, str]]]:
        token = token.strip()
        if not _TRELLO_TOKEN.fullmatch(token):
            raise ConnectFlowRejected("invalid_provider_token", "That is not a Trello token")
        me = self._trello("GET", "/members/me?fields=id,username", token)
        if me.status_code in (400, 401, 403):
            raise ConnectFlowRejected(
                "invalid_provider_token", "Trello did not accept that token. Paste it again"
            )
        member = _json(me)
        boards = self._trello(
            "GET", "/members/me/boards?filter=open&fields=name&lists=open&list_fields=name", token
        )
        choices: list[dict[str, str]] = []
        for board in _json_list(boards):
            for item in board.get("lists") or []:
                if _TRELLO_ID.fullmatch(str(item.get("id", ""))):
                    choices.append(
                        {
                            "id": str(item["id"]),
                            "board": str(board.get("name", ""))[:100],
                            "list": str(item.get("name", ""))[:100],
                        }
                    )
        now = self._clock()
        connection = StoredConnection(
            account_id=account_id,
            provider="trello",
            status="needs_attention",
            external_id=str(member.get("id", "")),
            external_label=str(member.get("username") or member.get("id") or "trello")[:320],
            scopes=TRELLO_SCOPES,
            access_token=self._cipher.encrypt(token),
            refresh_token=None,
            expires_at=now + timedelta(days=TRELLO_TOKEN_DAYS),
            detail="choose the Trello list for prep issues",
        )
        return connection, choices[:_MAX_CHOICES]

    def _exchange(self, client: OAuthCodeClient, code: str, verifier: str) -> dict[str, Any]:
        if not code or len(code) > 4096:
            raise ConnectFlowRejected("oauth_exchange_failed", "The authorization code is missing")
        try:
            return client.exchange(code, verifier)
        except OAuthFailure as error:
            raise _exchange_failed(error) from None

    def _revoke(self, connection: StoredConnection) -> bool:
        provider = connection.provider
        if provider == "trello":
            token = self._cipher.decrypt(connection.access_token)
            return self._trello("DELETE", f"/tokens/{token}", token).ok
        secret = connection.refresh_token or connection.access_token
        if provider == "google":
            return self._revoke_google(self._cipher.decrypt(secret))
        access = self._cipher.decrypt(connection.access_token)
        expired = connection.expires_at is not None and connection.expires_at <= self._clock()
        if expired and connection.refresh_token and self._oauth["dropbox"] is not None:
            renewed = self._client("dropbox").refresh(
                self._cipher.decrypt(connection.refresh_token)
            )
            access = str(renewed["access_token"])
        # Dropbox disables the token used for this call and the refresh token behind it.
        response = self._http().post(
            DROPBOX_REVOKE_URL, headers={"Authorization": f"Bearer {access}"}, timeout=_TIMEOUT
        )
        return bool(response.ok)

    def _revoke_google(self, token: str) -> bool:
        response = self._http().post(GOOGLE_REVOKE_URL, data={"token": token}, timeout=_TIMEOUT)
        return bool(response.ok)

    def _trello(self, method: str, path: str, token: str) -> requests.Response:
        # Key and token travel in the Authorization header, never in the URL (URLs get logged).
        headers = {
            "Accept": "application/json",
            "Authorization": (
                f'OAuth oauth_consumer_key="{self._trello_key}", oauth_token="{token}"'
            ),
        }
        try:
            response = self._http().request(
                method, f"{TRELLO_API}{path}", headers=headers, timeout=_TIMEOUT
            )
        except requests.RequestException as error:
            raise ProviderUnavailable("Trello could not be reached; try again shortly") from error
        if response.status_code == 429 or response.status_code >= 500:
            raise ProviderUnavailable("Trello is temporarily unavailable; try again shortly")
        return response

    def _client(self, provider: str) -> OAuthCodeClient:
        client = self._oauth.get(provider)
        if client is None:
            raise ConnectionsUnavailable(f"This deployment cannot connect {provider}")
        return client

    def _require_available(self, provider: str) -> None:
        if provider not in PROVIDERS or not self.available(provider):
            raise ConnectionsUnavailable(f"This deployment cannot connect {provider}")

    @staticmethod
    def _require_session(user: ActingUser, action: str, provider: str) -> None:
        if user.kind != "session":
            security_event(
                action, "denied", user.account_id, provider=provider, reason="session_required"
            )
            raise SessionRequired()

    @staticmethod
    def _best_effort(action: Callable[[], object]) -> None:
        try:
            action()
        except (requests.RequestException, OAuthFailure):
            logger.info("best-effort provider cleanup did not complete")

    def _lock_for(self, account_id: str, provider: str) -> threading.Lock:
        with self._locks_guard:
            return self._locks.setdefault((account_id, provider), threading.Lock())

    def _view(self, provider: str, stored: StoredConnection | None) -> ConnectionView:
        available = self.available(provider)
        if stored is None:
            return ConnectionView(provider, "not_connected", available)
        status, detail = stored.status, stored.detail
        expired = stored.expires_at is not None and stored.expires_at <= self._clock()
        if provider == "trello" and expired and status == "connected":
            status, detail = "needs_attention", "the Trello token expired"
        return ConnectionView(
            provider=provider,
            status=status,
            available=available,
            account=stored.external_label,
            scopes=stored.scopes.replace(",", " ").split(),
            # Only Trello's expiry matters to the user; OAuth access tokens renew themselves.
            expires_at=stored.expires_at if provider == "trello" else None,
            connected_at=stored.created_at,
            detail=detail,
            settings=dict(stored.settings),
        )


def _with_choices(view: ConnectionView, choices: list[dict[str, str]]) -> ConnectionView:
    return ConnectionView(**{**view.__dict__, "choices": choices})


def _exchange_failed(error: OAuthFailure) -> Exception:
    if error.unreachable:
        return ProviderUnavailable("The provider could not be reached; try connecting again")
    return ConnectFlowRejected(
        "oauth_exchange_failed",
        f"The provider refused the authorization ({error.error}). Codes work once and expire "
        "quickly: run the connect command again",
    )


def _expiry(token: dict[str, Any], now: datetime) -> datetime | None:
    try:
        seconds = int(token["expires_in"])
    except (KeyError, TypeError, ValueError):
        return None
    return now + timedelta(seconds=seconds)


def _hash(state: str) -> str:
    return hashlib.sha256(state.encode()).hexdigest()


def _json(response: requests.Response) -> dict[str, Any]:
    try:
        body = response.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


def _json_list(response: requests.Response) -> list[dict[str, Any]]:
    try:
        body = response.json()
    except ValueError:
        return []
    return [item for item in body if isinstance(item, dict)] if isinstance(body, list) else []
