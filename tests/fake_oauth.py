"""Fake Google, Dropbox and Trello endpoints for offline tests of sign-in and connections.

:class:`FakeProviders` is a ``requests`` transport adapter: mounted on a session it answers
the HTTPS calls our code makes (token, key set, revoke, account, Trello REST) the way the
real services do where it matters for security: an authorization code works once, the PKCE
verifier must match the challenge of the request that produced the code, the client secret
is checked, a revoked token stops working, and ID tokens are really signed (RS256) with a
key published at the key-set URL. :meth:`FakeProviders.browser` plays the user's browser:
it "visits" an authorization URL and returns the query the provider would redirect with.

Every secret this fake hands out is recorded in ``secrets`` so tests can assert that none
of them appears in logs or responses.
"""

from __future__ import annotations

import base64
import hashlib
import json
import time
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qs, urlsplit

import requests
from joserfc import jwt
from joserfc.jwk import RSAKey
from requests.adapters import BaseAdapter

GOOGLE_CLIENT = ("google-client-id", "google-client-secret")
DROPBOX_CLIENT = ("dropbox-app-key", "dropbox-app-secret")
TRELLO_KEY = "trellokey0123456789abcdef"
REDIRECT = "http://127.0.0.1:8765/callback"
LIST_A = "a" * 24
LIST_B = "b" * 24


@dataclass
class _Code:
    provider: str
    user: str
    challenge: str
    scope: str
    nonce: str | None
    redirect_uri: str
    used: bool = False


@dataclass
class FakeProviders(BaseAdapter):
    """State of the three fake providers. ``expires_in`` is what token answers advertise."""

    expires_in: int = 3600
    #: Dropbox style: refreshing returns a replacement refresh token and kills the old one.
    rotate_refresh: bool = False
    #: Scopes the "user" leaves ticked on Google's consent screen (None: all requested).
    google_grants: str | None = None
    codes: dict[str, _Code] = field(default_factory=dict)
    access: dict[str, tuple[str, str]] = field(default_factory=dict)  # token -> (provider, user)
    refresh: dict[str, tuple[str, str, str]] = field(default_factory=dict)  # -> +scope
    trello_tokens: dict[str, str] = field(default_factory=dict)  # token -> username
    trello_lists: dict[str, list[tuple[str, str, str]]] = field(default_factory=dict)
    revoked: list[str] = field(default_factory=list)
    calls: list[tuple[str, str]] = field(default_factory=list)
    secrets: list[str] = field(default_factory=list)
    down: bool = False
    _count: int = 0

    def __post_init__(self) -> None:
        super().__init__()
        self.rsa = RSAKey.generate_key(2048, {"kid": "test-key-1"}, private=True)

    # -- wiring ---------------------------------------------------------------------------

    def mount(self, session: requests.Session) -> None:
        session.mount("https://", self)

    def session(self) -> requests.Session:
        session = requests.Session()
        self.mount(session)
        return session

    def close(self) -> None:
        pass

    # -- the user's browser ---------------------------------------------------------------

    def browser(self, url: str, user: str = "alice", *, deny: bool = False) -> dict[str, str]:
        """Visit an authorization URL as ``user``; returns the redirect's query parameters."""
        parts = urlsplit(url)
        query = {k: v[0] for k, v in parse_qs(parts.query).items()}
        provider = "google" if "google" in parts.netloc else "dropbox"
        client_id = GOOGLE_CLIENT[0] if provider == "google" else DROPBOX_CLIENT[0]
        assert query["client_id"] == client_id, "authorization request for an unknown client"
        assert query["redirect_uri"] == REDIRECT, "redirect_uri is not the registered one"
        assert query["response_type"] == "code"
        assert query["code_challenge_method"] == "S256" and len(query["code_challenge"]) == 43
        if deny:
            return {"state": query["state"], "error": "access_denied"}
        code = self._secret(f"code-{provider}-{user}")
        scope = query["scope"]
        if provider == "google" and self.google_grants is not None:
            scope = self.google_grants
        self.codes[code] = _Code(
            provider, user, query["code_challenge"], scope, query.get("nonce"), REDIRECT
        )
        return {"state": query["state"], "code": code}

    def trello_token(self, username: str = "alice") -> str:
        """The token Trello would show ``username`` after they click Allow."""
        token = self._secret(f"trello{username}").replace("-", "") + "0" * 40
        token = token[:64]
        self.secrets.append(token)
        self.trello_tokens[token] = username
        self.trello_lists.setdefault(
            username, [(LIST_A, "Team board", "To do"), (LIST_B, "Team board", "Doing")]
        )
        return token

    def owner_of(self, access_token: str) -> str | None:
        """Which fake user an access token belongs to (None if unknown or revoked)."""
        if access_token in self.trello_tokens:
            return self.trello_tokens[access_token]
        return self.access.get(access_token, (None, None))[1]

    def revoke_everything_of(self, user: str, provider: str | None = None) -> None:
        """The user removed the app in the settings of ``provider`` (default: of all three)."""
        for table in (self.access, self.refresh):
            for token in [
                t for t, owner in table.items() if owner[1] == user and provider in (None, owner[0])
            ]:
                del table[token]
        if provider in (None, "trello"):
            for token in [t for t, owner in self.trello_tokens.items() if owner == user]:
                del self.trello_tokens[token]

    # -- HTTP -----------------------------------------------------------------------------

    def send(self, request: Any, **_: Any) -> requests.Response:  # type: ignore[override]
        url = urlsplit(request.url)
        self.calls.append((request.method, f"{url.netloc}{url.path}"))
        if self.down:
            raise requests.ConnectionError("fake provider is down")
        body = request.body or ""
        if isinstance(body, bytes):
            body = body.decode()
        form = {k: v[0] for k, v in parse_qs(body).items()}
        route = f"{url.netloc}{url.path}"
        headers = {k.lower(): v for k, v in request.headers.items()}
        if route in ("oauth2.googleapis.com/token", "api.dropboxapi.com/oauth2/token"):
            provider = "google" if "google" in route else "dropbox"
            return self._token(request, provider, form, headers)
        if route == "www.googleapis.com/oauth2/v3/certs":
            return _answer(request, 200, {"keys": [self.rsa.as_dict(private=False)]})
        if route == "oauth2.googleapis.com/revoke":
            return self._revoke(request, form.get("token", ""))
        if route == "api.dropboxapi.com/2/auth/token/revoke":
            return self._revoke(request, _bearer(headers))
        if route == "api.dropboxapi.com/2/users/get_current_account":
            owner = self.access.get(_bearer(headers))
            if owner is None:
                return _answer(request, 401, {"error": "invalid_access_token"})
            return _answer(
                request,
                200,
                {"account_id": f"dbid:{owner[1]}", "email": f"{owner[1]}@dropbox.test"},
            )
        if url.netloc == "api.trello.com":
            return self._trello(request, url.path, headers)
        return _answer(request, 404, {"error": "no such fake endpoint"})

    def _token(
        self, request: Any, provider: str, form: dict[str, str], headers: dict[str, str]
    ) -> requests.Response:
        client = GOOGLE_CLIENT if provider == "google" else DROPBOX_CLIENT
        expected = base64.b64encode(f"{client[0]}:{client[1]}".encode()).decode()
        in_body = (form.get("client_id"), form.get("client_secret")) == client
        if headers.get("authorization") != f"Basic {expected}" and not in_body:
            return _answer(request, 401, {"error": "invalid_client"})
        if form.get("grant_type") == "authorization_code":
            code = self.codes.get(form.get("code", ""))
            verifier = form.get("code_verifier", "")
            challenge = (
                base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
                .rstrip(b"=")
                .decode()
            )
            if (
                code is None
                or code.used
                or code.provider != provider
                or code.challenge != challenge
                or form.get("redirect_uri") != code.redirect_uri
            ):
                return _answer(
                    request,
                    400,
                    {"error": "invalid_grant", "error_description": "SECRET-DESCRIPTION code"},
                )
            code.used = True
            return _answer(request, 200, self._issue(provider, code.user, code.scope, code.nonce))
        if form.get("grant_type") == "refresh_token":
            old = form.get("refresh_token", "")
            known = self.refresh.get(old)
            if known is None or known[0] != provider:
                return _answer(request, 400, {"error": "invalid_grant"})
            answer = self._issue(provider, known[1], known[2], None, with_refresh=False)
            if self.rotate_refresh:
                del self.refresh[old]
                replacement = self._secret(f"refresh-{provider}-{known[1]}")
                self.refresh[replacement] = known
                answer["refresh_token"] = replacement
            return _answer(request, 200, answer)
        return _answer(request, 400, {"error": "unsupported_grant_type"})

    def _issue(
        self, provider: str, user: str, scope: str, nonce: str | None, *, with_refresh: bool = True
    ) -> dict[str, Any]:
        access = self._secret(f"access-{provider}-{user}")
        self.access[access] = (provider, user)
        answer: dict[str, Any] = {
            "access_token": access,
            "token_type": "Bearer",
            "expires_in": self.expires_in,
            "scope": scope,
        }
        if with_refresh:
            refresh = self._secret(f"refresh-{provider}-{user}")
            self.refresh[refresh] = (provider, user, scope)
            answer["refresh_token"] = refresh
        if provider == "dropbox":
            answer["account_id"] = f"dbid:{user}"
        if provider == "google" and "openid" in scope.split():
            answer["id_token"] = self.id_token(user, nonce=nonce)
        return answer

    def id_token(
        self,
        user: str,
        *,
        nonce: str | None = None,
        audience: str = GOOGLE_CLIENT[0],
        issuer: str = "https://accounts.google.com",
        expires_in: int = 3600,
        key: RSAKey | None = None,
        email_verified: bool = True,
    ) -> str:
        now = int(time.time())
        claims: dict[str, Any] = {
            "iss": issuer,
            "aud": audience,
            "sub": f"google-sub-{user}",
            "email": f"{user}@example.test",
            "email_verified": email_verified,
            "iat": now,
            "exp": now + expires_in,
        }
        if nonce is not None:
            claims["nonce"] = nonce
        signing = key or self.rsa
        return jwt.encode({"alg": "RS256", "kid": "test-key-1"}, claims, signing, ["RS256"])

    def _revoke(self, request: Any, token: str) -> requests.Response:
        owner = self.access.get(token) or self.refresh.get(token)
        if owner is None:
            return _answer(request, 400, {"error": "invalid_token"})
        self.revoked.append(token)
        self.revoke_everything_of(owner[1], owner[0])
        return _answer(request, 200, {})

    def _trello(self, request: Any, path: str, headers: dict[str, str]) -> requests.Response:
        auth = headers.get("authorization", "")
        key_ok = f'oauth_consumer_key="{TRELLO_KEY}"' in auth
        token = auth.rpartition('oauth_token="')[2].rstrip('"')
        user = self.trello_tokens.get(token)
        if not key_ok or user is None:
            return _answer(request, 401, {"message": "invalid token"})
        if path == "/1/members/me":
            return _answer(request, 200, {"id": f"trello-{user}", "username": user})
        if path == "/1/members/me/boards":
            boards: dict[str, list[dict[str, str]]] = {}
            for list_id, board, name in self.trello_lists[user]:
                boards.setdefault(board, []).append({"id": list_id, "name": name})
            return _answer(
                request, 200, [{"name": name, "lists": lists} for name, lists in boards.items()]
            )
        if path.startswith("/1/lists/"):
            wanted = path.rsplit("/", 1)[1]
            for list_id, _, name in self.trello_lists[user]:
                if list_id == wanted:
                    return _answer(request, 200, {"id": list_id, "name": name, "closed": False})
            return _answer(request, 404, {"message": "not found"})
        if path.startswith("/1/tokens/") and request.method == "DELETE":
            self.revoked.append(token)
            del self.trello_tokens[token]
            return _answer(request, 200, {})
        return _answer(request, 404, {"message": "no such fake endpoint"})

    def _secret(self, label: str) -> str:
        self._count += 1
        value = (
            f"{label}-{self._count}-{hashlib.sha256(str(self._count).encode()).hexdigest()[:24]}"
        )
        self.secrets.append(value)
        return value


def _bearer(headers: dict[str, str]) -> str:
    return headers.get("authorization", "").removeprefix("Bearer ")


def _answer(request: Any, status: int, body: Any) -> requests.Response:
    response = requests.Response()
    response.status_code = status
    response._content = json.dumps(body).encode()
    response.headers["Content-Type"] = "application/json"
    response.request = request
    response.url = request.url
    return response
