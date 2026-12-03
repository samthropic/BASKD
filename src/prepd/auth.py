"""What ``prepd login`` and ``prepd connect`` need on the user's machine.

* :func:`pkce_pair`: the client's own PKCE verifier and S256 challenge (RFC 7636).
* :class:`LoopbackAuthorizer`: opens the system browser and waits on ``127.0.0.1`` for the
  provider to send it back with ``code`` and ``state``. It listens on the loopback address
  only, answers one request, and never follows a redirect anywhere else.
* :class:`KeyringCredentials`: keeps the session token in the operating system's credential
  store (macOS Keychain, Windows Credential Locker, Secret Service). When no such store
  exists (a bare server), it falls back to a file only its owner can read, and says so.

No secret is built into the client: the OAuth client secrets live in the services.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
import time
import webbrowser
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import parse_qs, urlsplit

SERVICE_NAME = "prepd"
LOOPBACK_HOSTS = ("127.0.0.1", "localhost")
DONE_PAGE = (
    b"<!doctype html><meta charset=utf-8><title>Prepd</title>"
    b"<p>You can close this tab and go back to the terminal.</p>"
)


class AuthorizationFailed(Exception):
    """The browser step did not end with a usable answer."""


def pkce_pair() -> tuple[str, str]:
    """A fresh (verifier, S256 challenge)."""
    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return verifier, base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


class Authorizer(Protocol):
    """Sends the user to ``url`` and returns the query the provider sent back."""

    def __call__(self, url: str, redirect_uri: str) -> dict[str, str]: ...


class CredentialStore(Protocol):
    """Where the session token of one agent service lives between runs."""

    def load(self, service_url: str) -> str | None: ...

    def save(self, service_url: str, token: str) -> None: ...

    def clear(self, service_url: str) -> None: ...

    def describe(self) -> str: ...


class LoopbackAuthorizer:
    def __init__(
        self,
        open_browser: Callable[[str], object] = webbrowser.open,
        announce: Callable[[str], None] = print,
        timeout: float = 300.0,
    ) -> None:
        self._open = open_browser
        self._announce = announce
        self._timeout = timeout

    def __call__(self, url: str, redirect_uri: str) -> dict[str, str]:
        target = urlsplit(redirect_uri)
        if target.scheme != "http" or target.hostname not in LOOPBACK_HOSTS or not target.port:
            raise AuthorizationFailed(
                f"the service asked to return to {redirect_uri}, which is not a local address"
            )
        received: dict[str, str] = {}
        path = target.path or "/"

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                request = urlsplit(self.path)
                if request.path != path:
                    self.send_error(404)
                    return
                for key, values in parse_qs(request.query).items():
                    received[key] = values[0]
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(DONE_PAGE)))
                self.end_headers()
                self.wfile.write(DONE_PAGE)

            def log_message(self, format: str, *args: Any) -> None:
                """Silence the default log line: it would print the code and state."""

        try:
            server = HTTPServer((target.hostname, target.port), Handler)
        except OSError as error:
            raise AuthorizationFailed(
                f"cannot listen on {target.hostname}:{target.port} ({error.strerror}); "
                "close whatever uses that port and try again"
            ) from error
        deadline = time.monotonic() + self._timeout
        try:
            self._announce(f"Opening your browser. If it does not open, visit:\n  {url}")
            self._open(url)
            while not received:  # other paths (a favicon request) are answered 404 and ignored
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise AuthorizationFailed("no answer from the browser; nothing was changed")
                server.timeout = remaining
                server.handle_request()
        finally:
            server.server_close()
        if "error" in received:
            raise AuthorizationFailed(f"the provider refused: {received['error']}")
        if "code" not in received or "state" not in received:
            raise AuthorizationFailed("the provider's answer had no code")
        return received


class FileCredentials:
    """Tokens in one JSON file readable by its owner only. The fallback, not the default."""

    def __init__(self, path: Path) -> None:
        self._path = path

    def load(self, service_url: str) -> str | None:
        value = self._read().get(service_url)
        return value if isinstance(value, str) and value else None

    def save(self, service_url: str, token: str) -> None:
        self._write(self._read() | {service_url: token})

    def clear(self, service_url: str) -> None:
        data = self._read()
        if data.pop(service_url, None) is not None:
            self._write(data)

    def describe(self) -> str:
        return f"the file {self._path} (readable only by you)"

    def _read(self) -> dict[str, Any]:
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def _write(self, data: dict[str, Any]) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        handle = os.open(self._path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(handle, "w", encoding="utf-8") as file:
            json.dump(data, file)
        os.chmod(self._path, 0o600)


class KeyringCredentials:
    """Tokens in the operating system credential store, via the ``keyring`` library."""

    def __init__(self, backend: Any, fallback: FileCredentials) -> None:
        self._backend = backend
        self._fallback = fallback

    def load(self, service_url: str) -> str | None:
        if self._backend is None:
            return self._fallback.load(service_url)
        value = self._backend.get_password(SERVICE_NAME, service_url)
        return str(value) if value else None

    def save(self, service_url: str, token: str) -> None:
        if self._backend is None:
            self._fallback.save(service_url, token)
        else:
            self._backend.set_password(SERVICE_NAME, service_url, token)

    def clear(self, service_url: str) -> None:
        if self._backend is None:
            self._fallback.clear(service_url)
            return
        if self._backend.get_password(SERVICE_NAME, service_url):
            self._backend.delete_password(SERVICE_NAME, service_url)

    def describe(self) -> str:
        if self._backend is None:
            return self._fallback.describe()
        return "your operating system's credential store"


def default_credentials(env: Any) -> CredentialStore:
    """The OS credential store when there is one; else a private file under the config dir.

    ``PREPD_CREDENTIALS_FILE`` forces the file (for headless machines and tests).
    """
    forced = env.get("PREPD_CREDENTIALS_FILE")
    config = Path(env.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "prepd"
    fallback = FileCredentials(Path(forced) if forced else config / "credentials.json")
    if forced:
        return fallback
    return KeyringCredentials(_keyring_backend(), fallback)


def _keyring_backend() -> Any:  # pragma: no cover - depends on the machine's credential store
    try:
        import keyring
        from keyring.backends.fail import Keyring as NoKeyring

        backend = keyring.get_keyring()
    except Exception:
        return None
    return None if isinstance(backend, NoKeyring) else backend
