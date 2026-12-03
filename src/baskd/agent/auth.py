"""Who is calling the agent service: sign-in, sessions, access tokens and rate limits.

**Sign-in** is Google OpenID Connect (authorization code + PKCE) started from the ``prepd``
terminal client. The service is the OAuth client and holds the client secret; the terminal
client only relays the ``code`` its loopback listener received. Two things bind a sign-in to
the client that started it: the single-use ``state`` (stored hashed, ten minutes), and the
client's own PKCE pair. The client sends a challenge when it starts and must present the
matching verifier to finish, so a ``code`` and ``state`` seen in a browser address bar are
not enough to finish someone else's sign-in.

**Credentials** presented as ``Authorization: Bearer ...``:

* a *session* (``prepd_s_...``), created by sign-in. Opaque, stored hashed, revocable, with
  an absolute lifetime and an idle timeout. It may do everything its account may.
* a *personal access token* (``prepd_pat_...``), created from a session. Named, scoped
  (``chat``, ``approve``), expiring, revocable, shown once. It cannot manage connections,
  sessions or other tokens.
* an *operator key* from ``BASKD_AGENT_KEYS`` (the pre-Level-4 mechanism). Treated as an
  access token with both scopes for the account id it names; revoked by removing the entry.

Authentication says who is calling. What they may touch is decided where the data is read:
every store query filters by the account id returned here.

Limits are kept in memory per instance: a restart or a second instance resets or multiplies
them. They bound casual abuse and runaway clients, not a distributed attack.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from baskd.agent.accounts import AccountStore, Credential, LoginFlow
from baskd.oauth_client import OAuthCodeClient, OAuthFailure, new_secret, s256_challenge
from baskd.security_log import security_event

SESSION_PREFIX = "prepd_s_"
TOKEN_PREFIX = "prepd_pat_"
#: What an access token can be limited to. A session has both, plus account management.
SCOPES = ("chat", "approve")
GOOGLE_ISSUER = "https://accounts.google.com"
SIGN_IN_SCOPES = "openid email"
LOGIN_FLOW_TTL = timedelta(minutes=10)
#: A session's ``last_used_at`` is written at most this often.
_TOUCH_EVERY = timedelta(minutes=1)


class AuthError(Exception):
    """A refusal with the HTTP status and error code the client receives."""

    def __init__(
        self,
        status: int,
        code: str,
        message: str,
        *,
        retryable: bool = False,
        retry_after: int | None = None,
    ) -> None:
        super().__init__(message)
        self.status, self.code, self.message = status, code, message
        self.retryable = retryable
        self.retry_after = retry_after


@dataclass(frozen=True)
class Principal:
    """The authenticated caller of one request."""

    account_id: str
    #: Id of the session or token presented (not its secret).
    credential_id: str
    #: ``session``, ``token`` or ``static``.
    kind: str
    scopes: frozenset[str]
    expires_at: datetime | None = None

    def allows(self, scope: str) -> bool:
        return self.kind == "session" or scope in self.scopes


@dataclass(frozen=True)
class NewSession:
    token: str
    principal: Principal
    email: str
    created_account: bool


def hash_secret(secret: str) -> str:
    """What is stored instead of a session or token. They are random, so one SHA-256 suffices."""
    return hashlib.sha256(secret.encode()).hexdigest()


class Authenticator:
    """Turns a bearer credential into a :class:`Principal`, or refuses."""

    def __init__(
        self,
        accounts: AccountStore,
        static_keys: dict[str, str],
        *,
        idle_timeout: timedelta = timedelta(days=14),
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._accounts = accounts
        self._static = static_keys
        self._idle = idle_timeout
        self._clock = clock

    def authenticate(self, authorization: str | None) -> Principal:
        scheme, _, secret = (authorization or "").partition(" ")
        secret = secret.strip()
        if scheme.lower() != "bearer" or not secret:
            raise self._refuse("missing", "Sign in with `prepd login`, or send a bearer token")
        digest = hash_secret(secret)
        if secret.startswith(SESSION_PREFIX):
            return self._session(digest)
        if secret.startswith(TOKEN_PREFIX):
            return self._token(digest)
        for known, user in self._static.items():
            if hmac.compare_digest(known, digest):
                return Principal(user, "static:" + known[:12], "static", frozenset(SCOPES))
        raise self._refuse("unknown", "Unknown or revoked credential")

    def _session(self, digest: str) -> Principal:
        session = self._accounts.session_by_hash(digest)
        now = self._clock()
        if session is None:
            raise self._refuse("unknown", "Unknown or revoked credential")
        problem = self._problem(session, now)
        last_used = session.last_used_at or session.created_at
        if problem is None and now - last_used > self._idle:
            problem = "idle"
        if problem is not None:
            raise self._refuse(
                problem,
                "This session has ended; run `prepd login`",
                session.account_id,
                session.id,
            )
        if now - last_used > _TOUCH_EVERY:
            self._accounts.touch_session(session.id, now)
        return Principal(
            session.account_id, session.id, "session", frozenset(SCOPES), session.expires_at
        )

    def _token(self, digest: str) -> Principal:
        token = self._accounts.token_by_hash(digest)
        now = self._clock()
        if token is None:
            raise self._refuse("unknown", "Unknown or revoked credential")
        problem = self._problem(token, now)
        if problem is not None:
            raise self._refuse(
                problem, "This access token is expired or revoked", token.account_id, token.id
            )
        if now - (token.last_used_at or token.created_at) > _TOUCH_EVERY:
            self._accounts.touch_token(token.id, now)
        scopes = frozenset(token.scopes) & frozenset(SCOPES)
        return Principal(token.account_id, token.id, "token", scopes, token.expires_at)

    def still_valid(self, account_id: str, credential_id: str, kind: str, scope: str) -> bool:
        """Whether a credential that authenticated earlier still stands, with ``scope``.

        For work that runs after the request that asked for it (background tasks, DESIGN.md
        P12): the credential is looked up by its id, not its secret, and must still belong to
        ``account_id``, be unrevoked, unexpired, on an enabled account, and grant ``scope``.
        The idle timeout is not applied, since the request that queued the work was a use.
        """
        if kind == "static":
            return any(
                user == account_id and "static:" + known[:12] == credential_id
                for known, user in self._static.items()
            )
        if kind == "session":
            found = self._accounts.sessions(account_id)
        elif kind == "token":
            found = self._accounts.tokens(account_id)
        else:
            return False
        credential = next((c for c in found if c.id == credential_id), None)
        if credential is None or self._problem(credential, self._clock()) is not None:
            return False
        return kind == "session" or scope in credential.scopes

    def _problem(self, credential: Credential, now: datetime) -> str | None:
        if credential.revoked_at is not None:
            return "revoked"
        if credential.expires_at <= now:
            return "expired"
        account = self._accounts.account(credential.account_id)
        if account is None or account.disabled:
            return "account_disabled"
        return None

    @staticmethod
    def _refuse(
        reason: str, message: str, account_id: str | None = None, credential: str | None = None
    ) -> AuthError:
        security_event("authenticate", "denied", account_id, reason=reason, credential=credential)
        return AuthError(401, "unauthorized", message)


class SignIn:
    """Google sign-in for the terminal client, and the session it ends in."""

    def __init__(
        self,
        accounts: AccountStore,
        google: OAuthCodeClient | None,
        *,
        allowlist: str = "",
        session_lifetime: timedelta = timedelta(days=30),
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._accounts = accounts
        self._google = google
        self._allow = [item.strip().lower() for item in allowlist.split(",") if item.strip()]
        self._lifetime = session_lifetime
        self._clock = clock

    def start(self, client_challenge: str) -> dict[str, str]:
        """Begin a sign-in. ``client_challenge`` is the S256 challenge of the client's verifier."""
        google = self._configured()
        state, nonce, verifier = new_secret(), new_secret(), new_secret()
        now = self._clock()
        self._accounts.add_login_flow(
            hash_secret(state),
            LoginFlow(client_challenge, nonce, verifier, now + LOGIN_FLOW_TTL),
            now,
        )
        url = google.authorization_url(
            scope=SIGN_IN_SCOPES,
            state=state,
            code_verifier=verifier,
            nonce=nonce,
            prompt="select_account",
        )
        security_event("login.start", "success")
        return {"authorization_url": url, "state": state, "redirect_uri": google.redirect_uri}

    def complete(self, state: str, code: str, client_verifier: str, label: str) -> NewSession:
        """Finish a sign-in. Any failure leaves no session and spends the ``state``."""
        google = self._configured()
        flow = self._accounts.take_login_flow(hash_secret(state))
        now = self._clock()
        if flow is None or flow.expires_at <= now:
            raise self._denied("state_mismatch")
        if not hmac.compare_digest(s256_challenge(client_verifier), flow.client_challenge):
            raise self._denied("client_mismatch")
        try:
            token = google.exchange(code, flow.code_verifier)
            claims = google.verify_id_token(str(token.get("id_token", "")), nonce=flow.nonce)
        except OAuthFailure as error:
            security_event("login.complete", "denied", reason=error.error)
            if error.unreachable:
                raise AuthError(
                    503,
                    "signin_unavailable",
                    "Google could not be reached; try again",
                    retryable=True,
                ) from None
            raise AuthError(
                400, "signin_failed", "Google did not confirm the sign-in. Run `prepd login` again"
            ) from None
        email = str(claims.get("email", "")).lower()
        if self._allow and not (claims.get("email_verified") is True and self._allowed(email)):
            security_event("login.complete", "denied", reason="not_invited")
            raise AuthError(403, "not_invited", "This Google account is not on Prepd's invite list")
        # The account is found by Google's stable subject. The email is only a label.
        account, created = self._accounts.account_for_identity(
            GOOGLE_ISSUER, str(claims["sub"]), email, now
        )
        if account.disabled:
            security_event("login.complete", "denied", account.id, reason="account_disabled")
            raise AuthError(403, "account_disabled", "This account is disabled")
        secret = SESSION_PREFIX + secrets.token_urlsafe(32)
        expires = now + self._lifetime
        session_id = self._accounts.create_session(
            account.id, hash_secret(secret), label[:80], expires, now
        )
        security_event(
            "login.complete",
            "success",
            account.id,
            credential=session_id,
            kind="new_account" if created else "returning",
        )
        principal = Principal(account.id, session_id, "session", frozenset(SCOPES), expires)
        return NewSession(secret, principal, account.email, created)

    def _configured(self) -> OAuthCodeClient:
        if self._google is None:
            raise AuthError(
                503, "signin_not_configured", "Sign-in is not set up on this deployment"
            )
        return self._google

    def _allowed(self, email: str) -> bool:
        domain = "@" + email.rpartition("@")[2]
        return email in self._allow or domain in self._allow

    @staticmethod
    def _denied(reason: str) -> AuthError:
        security_event("login.complete", "denied", reason=reason)
        return AuthError(
            400,
            "oauth_state_mismatch",
            "This sign-in is unknown, expired, already used, or was started by another client. "
            "Run `prepd login` again",
        )


class RateLimiter:
    """At most ``limit`` events per ``window`` seconds per key (sliding window, in memory)."""

    def __init__(
        self, limit: int, window: float = 60.0, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self._limit = limit
        self._window = window
        self._clock = clock
        self._events: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def check(self, key: str) -> int | None:
        """Count one event. Returns None if allowed, else the seconds until one is."""
        now = self._clock()
        with self._lock:
            events = self._events.setdefault(key, deque())
            while events and now - events[0] >= self._window:
                events.popleft()
            if len(events) >= self._limit:
                return max(1, int(self._window - (now - events[0])) + 1)
            events.append(now)
            if len(self._events) > 10_000:  # forget idle keys rather than grow without bound
                for stale in [k for k, v in self._events.items() if not v]:
                    del self._events[stale]
            return None
