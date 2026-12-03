"""OAuth 2.0 authorization code + PKCE, and OpenID Connect ID-token checks, on Authlib.

Both services use this one wrapper: the agent service to sign users in with Google, the API
service to connect a user's Google Calendar and Dropbox. Authlib builds the authorization
URL, performs the code exchange and the refresh; ``joserfc`` verifies ID-token signatures
against the provider's published keys. Nothing here invents a protocol step.

What callers get back on failure is :class:`OAuthFailure` with the provider's error *code*
only (``invalid_grant``, ``access_denied`` ...). Error descriptions and response bodies are
dropped: they can quote codes and tokens. It cannot tell a revoked refresh token from an
expired one; both are ``invalid_grant``.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

import requests
from authlib.common.security import generate_token
from authlib.integrations.base_client.errors import OAuthError
from authlib.integrations.requests_client import OAuth2Session
from authlib.oauth2.rfc7636 import create_s256_code_challenge
from joserfc import jwt
from joserfc.errors import JoseError
from joserfc.jwk import KeySet

#: Lets tests mount fake HTTPS adapters on every session this module opens.
Mount = Callable[[requests.Session], None]

_JWKS_TTL_SECONDS = 3600


@dataclass(frozen=True)
class OAuthProvider:
    """The endpoints of one authorization server."""

    name: str
    authorize_url: str
    token_url: str
    jwks_url: str | None = None
    issuers: tuple[str, ...] = ()
    #: Fixed query parameters of the authorization request (e.g. ``access_type=offline``).
    authorize_params: Mapping[str, str] = field(default_factory=dict)


GOOGLE = OAuthProvider(
    name="google",
    authorize_url="https://accounts.google.com/o/oauth2/v2/auth",
    token_url="https://oauth2.googleapis.com/token",
    jwks_url="https://www.googleapis.com/oauth2/v3/certs",
    issuers=("https://accounts.google.com", "accounts.google.com"),
)

DROPBOX = OAuthProvider(
    name="dropbox",
    authorize_url="https://www.dropbox.com/oauth2/authorize",
    token_url="https://api.dropboxapi.com/oauth2/token",
)


class OAuthFailure(Exception):
    """The provider refused, or could not be reached (``unreachable``).

    ``error`` is a short code that is safe to log and to show.
    """

    def __init__(self, error: str, *, unreachable: bool = False) -> None:
        super().__init__(error)
        self.error = error
        self.unreachable = unreachable


def new_secret(length: int = 48) -> str:
    """A random URL-safe string for ``state``, ``nonce`` or a PKCE verifier (43-128 chars)."""
    return str(generate_token(length))


def s256_challenge(verifier: str) -> str:
    """The PKCE ``S256`` code challenge of ``verifier`` (RFC 7636)."""
    return str(create_s256_code_challenge(verifier))


class OAuthCodeClient:
    """A confidential client of one provider. Holds the client secret; makes no call until used."""

    def __init__(
        self,
        provider: OAuthProvider,
        client_id: str,
        client_secret: str,
        redirect_uri: str,
        *,
        mount: Mount | None = None,
        timeout: float = 10.0,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.provider = provider
        self.client_id = client_id
        self._client_secret = client_secret
        self.redirect_uri = redirect_uri
        self._mount = mount
        self._timeout = timeout
        self._clock = clock
        self._jwks: KeySet | None = None
        self._jwks_fetched = 0.0

    def authorization_url(
        self, *, scope: str, state: str, code_verifier: str, **params: str
    ) -> str:
        """Where to send the user's browser. ``state`` and the verifier stay with the caller."""
        url, _ = self._oauth(scope=scope).create_authorization_url(
            self.provider.authorize_url,
            state=state,
            code_verifier=code_verifier,
            **{**self.provider.authorize_params, **params},
        )
        return str(url)

    def exchange(self, code: str, code_verifier: str) -> dict[str, Any]:
        """Trade an authorization code for tokens. A used or foreign code is ``invalid_grant``."""
        return self._token_call(
            lambda session: session.fetch_token(
                self.provider.token_url,
                grant_type="authorization_code",
                code=code,
                code_verifier=code_verifier,
                redirect_uri=self.redirect_uri,
                timeout=self._timeout,
            )
        )

    def refresh(self, refresh_token: str) -> dict[str, Any]:
        """A new access token. The answer may carry a replacement ``refresh_token``."""
        return self._token_call(
            lambda session: session.refresh_token(
                self.provider.token_url, refresh_token=refresh_token, timeout=self._timeout
            )
        )

    def session(self) -> requests.Session:
        """A plain HTTPS session (no credentials attached) with the test adapters mounted."""
        session = requests.Session()
        if self._mount is not None:
            self._mount(session)
        return session

    def verify_id_token(self, id_token: str, *, nonce: str | None = None) -> dict[str, Any]:
        """Claims of a valid ID token: signature, issuer, audience, expiry and nonce checked."""
        if not self.provider.jwks_url:
            raise OAuthFailure("id_token_unsupported")
        for attempt in (0, 1):
            keys = self._key_set(force=attempt == 1)
            try:
                decoded = jwt.decode(id_token, keys, algorithms=["RS256"])
                break
            except (JoseError, ValueError, TypeError) as error:
                # A key we have not seen may be new: fetch the key set once more, then give up.
                if attempt == 1:
                    raise OAuthFailure("invalid_id_token") from error
        checks: dict[str, Any] = {
            "iss": {"essential": True, "values": list(self.provider.issuers)},
            "aud": {"essential": True, "value": self.client_id},
            "sub": {"essential": True},
            "exp": {"essential": True},
        }
        if nonce is not None:
            checks["nonce"] = {"essential": True, "value": nonce}
        try:
            jwt.JWTClaimsRegistry(now=lambda: int(self._clock()), leeway=60, **checks).validate(
                decoded.claims
            )
        except (JoseError, ValueError, TypeError) as error:
            raise OAuthFailure("invalid_id_token") from error
        return dict(decoded.claims)

    # -- internals ----------------------------------------------------------------------

    def _oauth(self, scope: str | None = None) -> Any:
        session = OAuth2Session(
            self.client_id,
            self._client_secret,
            scope=scope,
            redirect_uri=self.redirect_uri,
            code_challenge_method="S256",
        )
        if self._mount is not None:
            self._mount(session)
        return session

    def _token_call(self, call: Callable[[Any], Any]) -> dict[str, Any]:
        try:
            token = call(self._oauth())
        except OAuthError as error:
            raise OAuthFailure(_code(error.error)) from None
        except requests.RequestException as error:
            raise OAuthFailure("unreachable", unreachable=True) from error
        except ValueError as error:  # an answer that is not JSON
            raise OAuthFailure("invalid_response") from error
        if not isinstance(token, Mapping) or not token.get("access_token"):
            raise OAuthFailure("invalid_response")
        return dict(token)

    def _key_set(self, *, force: bool) -> KeySet:
        fresh = self._clock() - self._jwks_fetched < _JWKS_TTL_SECONDS
        if self._jwks is not None and fresh and not force:
            return self._jwks
        try:
            response = self.session().get(str(self.provider.jwks_url), timeout=self._timeout)
            response.raise_for_status()
            self._jwks = KeySet.import_key_set(response.json())
        except requests.RequestException as error:
            raise OAuthFailure("unreachable", unreachable=True) from error
        except (JoseError, ValueError, TypeError, KeyError) as error:
            raise OAuthFailure("invalid_response") from error
        self._jwks_fetched = self._clock()
        return self._jwks


def _code(value: object) -> str:
    """A provider error code, reduced to a short identifier."""
    text = "".join(ch for ch in str(value or "") if ch.isalnum() or ch in "_-.")[:40]
    return text or "oauth_error"
