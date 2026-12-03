"""The HTTP layer of the CLI, behind a small protocol so tests never touch the network.

Only the standard library is used: the CLI adds no dependency to the package.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from typing import Any, Protocol

JsonObject = dict[str, Any]

#: Seconds to wait for a service. Agent turns call a model and the providers, so be generous.
DEFAULT_TIMEOUT = 120.0


class ConnectionFailed(Exception):
    """The service could not be reached at all (no HTTP response)."""

    def __init__(self, url: str, reason: str) -> None:
        super().__init__(f"cannot reach {url}: is the service running? ({reason})")
        self.url = url


class Transport(Protocol):
    """Sends one JSON request and returns the status code and the decoded JSON body."""

    def send(
        self, method: str, url: str, headers: dict[str, str], body: JsonObject | None
    ) -> tuple[int, JsonObject]: ...


class UrllibTransport:
    """:class:`Transport` over ``urllib.request``.

    A non-2xx response is not an exception here: its JSON body (our error envelope) is
    returned with its status so the caller can render it. A body that is not JSON becomes
    ``{}``, and the caller reports the status code alone.
    """

    def __init__(self, timeout: float = DEFAULT_TIMEOUT) -> None:
        self._timeout = timeout

    def send(
        self, method: str, url: str, headers: dict[str, str], body: JsonObject | None
    ) -> tuple[int, JsonObject]:
        data = None if body is None else json.dumps(body).encode()
        request = urllib.request.Request(url, data=data, method=method)
        request.add_header("Accept", "application/json")
        if data is not None:
            request.add_header("Content-Type", "application/json")
        for name, value in headers.items():
            request.add_header(name, value)
        try:
            with urllib.request.urlopen(request, timeout=self._timeout) as response:
                return response.status, _decode(response.read())
        except urllib.error.HTTPError as error:
            return error.code, _decode(error.read())
        except (urllib.error.URLError, TimeoutError, OSError) as error:
            reason = getattr(error, "reason", error)
            raise ConnectionFailed(url, str(reason)) from error


def _decode(raw: bytes) -> JsonObject:
    try:
        value = json.loads(raw or b"{}")
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}
