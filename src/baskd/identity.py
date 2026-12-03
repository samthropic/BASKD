"""The user assertion: how the API service learns which user the agent service acts for.

The agent service authenticates the person (session or access token) and then signs a
short-lived JWT naming that account. The API service verifies the signature and claims on
every request; a user id in a body, a header or a model argument is never used.

* Algorithm ES256. The agent service holds the private key; the API service holds only the
  public key, so the API (or anyone who reads its configuration) cannot mint assertions.
* Claims: ``iss`` (``prepd-agent``), ``aud`` (``baskd-api``), ``sub`` (account id), ``sid``
  (id of the session or token the user presented), ``amr`` (``session`` | ``token`` |
  ``static``), ``iat``, ``exp`` and ``jti``.
* Lifetime: 60 seconds by default, and never accepted when ``exp - iat`` exceeds five
  minutes. Revoking a session stops new assertions at once; one already issued stays valid
  until it expires.

What it cannot do: it does not stop a replay inside its lifetime by someone who captured it
(the API keeps no ``jti`` list), and it says nothing about what the user may do. Authorization
happens where the data is.
"""

from __future__ import annotations

import sys
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from joserfc import jwt
from joserfc.errors import JoseError
from joserfc.jwk import ECKey

ISSUER = "prepd-agent"
AUDIENCE = "baskd-api"
ALGORITHM = "ES256"
HEADER = "X-Prepd-User-Assertion"
MAX_LIFETIME_SECONDS = 300
_KINDS = frozenset({"session", "token", "static"})


class InvalidAssertion(Exception):
    """The assertion is missing, malformed, expired, or not signed by the agent service."""


@dataclass(frozen=True)
class ActingUser:
    """Who a request acts for, taken from verified credentials only."""

    account_id: str
    #: Id (not the secret) of the session or access token the user presented.
    credential_id: str
    #: ``session`` (signed in), ``token`` (personal access token) or ``static`` (operator key).
    kind: str


class AssertionSigner:
    """Signs assertions with the agent service's private key (PEM, EC P-256)."""

    def __init__(
        self, private_pem: str, ttl_seconds: int = 60, clock: Callable[[], float] = time.time
    ) -> None:
        if not 0 < ttl_seconds <= MAX_LIFETIME_SECONDS:
            raise ValueError("assertion lifetime must be between 1 and 300 seconds")
        self._key = _ec_key(private_pem, private=True)
        self._ttl = ttl_seconds
        self._clock = clock

    def sign(self, user: ActingUser) -> str:
        now = int(self._clock())
        claims = {
            "iss": ISSUER,
            "aud": AUDIENCE,
            "sub": user.account_id,
            "sid": user.credential_id,
            "amr": user.kind,
            "iat": now,
            "exp": now + self._ttl,
            "jti": uuid.uuid4().hex,
        }
        return jwt.encode({"alg": ALGORITHM}, claims, self._key, algorithms=[ALGORITHM])


class AssertionVerifier:
    """Verifies assertions with the agent service's public key (PEM)."""

    def __init__(self, public_pem: str, clock: Callable[[], float] = time.time) -> None:
        self._key = _ec_key(public_pem, private=False)
        self._clock = clock

    def verify(self, token: str | None) -> ActingUser:
        """The acting user, or :class:`InvalidAssertion`. The reason is for logs only."""
        if not token:
            raise InvalidAssertion("missing")
        try:
            decoded = jwt.decode(token, self._key, algorithms=[ALGORITHM])
            registry = jwt.JWTClaimsRegistry(
                now=lambda: int(self._clock()),
                leeway=5,
                iss={"essential": True, "value": ISSUER},
                aud={"essential": True, "value": AUDIENCE},
                sub={"essential": True},
                exp={"essential": True},
                iat={"essential": True},
            )
            registry.validate(decoded.claims)
        except (JoseError, ValueError, TypeError) as error:
            raise InvalidAssertion(type(error).__name__) from error
        claims = decoded.claims
        sub, sid, kind = claims["sub"], claims.get("sid"), claims.get("amr")
        if not 0 < claims["exp"] - claims["iat"] <= MAX_LIFETIME_SECONDS:
            raise InvalidAssertion("lifetime")
        if not (isinstance(sub, str) and sub and isinstance(sid, str) and sid and kind in _KINDS):
            raise InvalidAssertion("claims")
        return ActingUser(account_id=sub, credential_id=sid, kind=str(kind))


def generate_keypair() -> tuple[str, str]:
    """A new P-256 key pair as (private PEM, public PEM)."""
    key = ec.generate_private_key(ec.SECP256R1())
    private = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    public = key.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    return private.decode(), public.decode()


def write_keypair(directory: Path) -> tuple[Path, Path]:
    """Write a new key pair into ``directory``; the private file is readable by its owner only.

    Refuses to overwrite: the two services must be given matching halves together.
    """
    private_path = directory / "assertion-private.pem"
    public_path = directory / "assertion-public.pem"
    if private_path.exists() or public_path.exists():
        raise FileExistsError(f"{directory} already holds an assertion key")
    private, public = generate_keypair()
    directory.mkdir(parents=True, exist_ok=True)
    private_path.touch(mode=0o600)
    private_path.write_text(private)
    public_path.write_text(public)
    return private_path, public_path


def _ec_key(pem: str, *, private: bool) -> ECKey:
    try:
        key = ECKey.import_key(pem.replace("\\n", "\n"))
    except (JoseError, ValueError, TypeError) as error:
        raise ValueError("the assertion key is not a PEM-encoded EC key") from error
    if key.curve_name != "P-256" or key.is_private != private:
        raise ValueError(
            "the assertion key must be a P-256 " + ("private" if private else "public") + " key"
        )
    return key


def main(argv: list[str] | None = None) -> int:
    """``python -m baskd.identity <directory>``: write a new key pair there."""
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1:
        print("usage: python -m baskd.identity <directory>", file=sys.stderr)
        return 2
    try:
        private_path, public_path = write_keypair(Path(args[0]))
    except FileExistsError as error:
        print(f"baskd.identity: {error}", file=sys.stderr)
        return 1
    print(f"private key (agent service, BASKD_AGENT_ASSERTION_PRIVATE_KEY): {private_path}")
    print(f"public key  (API service, BASKD_ASSERTION_PUBLIC_KEY):          {public_path}")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
