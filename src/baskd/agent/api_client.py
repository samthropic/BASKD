"""How the agent service calls the API service: over HTTP, with the API's own error model.

The agent never talks to a provider. Reads and writes go to the API service, which applies
its validation and error handling exactly as it does for any other client.

On Cloud Run the API service is private: callers need a Google identity token for it. The
agent service gets one for its own service account from the metadata server
(:func:`metadata_identity_token`). That token proves which *service* is calling; the user
behind the request is checked by the agent service before it calls.
"""

from __future__ import annotations

import json
import time
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol
from urllib.parse import quote

import httpx2

METADATA_IDENTITY_URL = (
    "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/identity"
)


@dataclass
class ApiError(Exception):
    """The API service answered with an error, or could not be reached.

    ``completed`` lists the workflow steps that finished before a failed one. ``reached``
    is False when the request may never have arrived; a write is then *uncertain*.
    """

    status: int
    code: str
    message: str
    retryable: bool = False
    failed_step: str | None = None
    completed: list[dict[str, Any]] = field(default_factory=list)
    reached: bool = True

    def __str__(self) -> str:
        return f"{self.code}: {self.message}"


class BaskdApi(Protocol):
    def list_events(self, start: datetime, end: datetime, limit: int) -> list[dict[str, Any]]: ...

    def get_event(self, event_id: str) -> dict[str, Any]: ...

    def meeting_prep(self, payload: dict[str, Any]) -> dict[str, Any]: ...


class HttpBaskdApi:
    """:class:`BaskdApi` over HTTP. ``token`` returns a bearer token, or None when not needed."""

    def __init__(
        self, client: httpx2.Client, token: Callable[[], str | None] = lambda: None
    ) -> None:
        self._client = client
        self._token = token

    def list_events(self, start: datetime, end: datetime, limit: int) -> list[dict[str, Any]]:
        body = self._call(
            "GET",
            "/events",
            params={"from": start.isoformat(), "to": end.isoformat(), "limit": str(limit)},
        )
        items: list[dict[str, Any]] = body.get("items", [])
        return items

    def get_event(self, event_id: str) -> dict[str, Any]:
        return self._call("GET", f"/events/{quote(event_id, safe='')}")

    def meeting_prep(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self._call("POST", "/workflows/meeting-prep", json=payload)

    def _call(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        headers = {}
        try:
            token = self._token()
        except Exception as error:
            # Nothing was sent, so the outcome is certain: no change happened.
            raise ApiError(
                503,
                "api_auth_unavailable",
                "Could not get credentials for the API service; nothing was sent",
                True,
            ) from error
        if token:
            headers["Authorization"] = f"Bearer {token}"
        try:
            response = self._client.request(method, path, headers=headers, **kwargs)
        except httpx2.TimeoutException as error:
            raise ApiError(
                504, "api_timeout", "The API service did not answer in time", reached=False
            ) from error
        except httpx2.HTTPError as error:
            raise ApiError(
                503, "api_unreachable", "The API service could not be reached", True, reached=False
            ) from error
        try:
            body: dict[str, Any] = response.json()
        except ValueError:
            body = {}
        if response.is_success:
            return body
        err = body.get("error", {}) if isinstance(body, dict) else {}
        raise ApiError(
            status=response.status_code,
            code=str(err.get("code", "api_error")),
            message=str(err.get("message", f"API service returned {response.status_code}")),
            retryable=bool(err.get("retryable", False)),
            failed_step=err.get("failed_step"),
            completed=list(err.get("completed") or []),
        )


class metadata_identity_token:
    """A cached Google identity token for ``audience`` from the Cloud Run metadata server."""

    def __init__(self, audience: str, fetch: Callable[[str], str] | None = None) -> None:
        self._audience = audience
        self._fetch = fetch or _fetch_from_metadata
        self._token: str | None = None
        self._expires = 0.0

    def __call__(self) -> str:
        if self._token is None or time.monotonic() >= self._expires:
            self._token = self._fetch(self._audience)
            self._expires = time.monotonic() + 45 * 60  # tokens live 60 minutes
        return self._token


def _fetch_from_metadata(audience: str) -> str:  # pragma: no cover - needs Cloud Run
    request = urllib.request.Request(
        f"{METADATA_IDENTITY_URL}?audience={audience}", headers={"Metadata-Flavor": "Google"}
    )
    with urllib.request.urlopen(request, timeout=5) as response:
        return str(response.read().decode())


def events_for_model(
    items: list[dict[str, Any]], prepared: dict[str, dict[str, Any]] | None = None
) -> str:
    """The fields the model needs, as JSON, labelled as data from the calendar.

    ``prepared`` maps event ids that Prepd already prepared for this user to the links of
    that run; each event says whether it is one of them.
    """
    prepared = prepared or {}
    events = [
        {
            "id": e.get("id"),
            "title": e.get("title"),
            "start": e.get("start"),
            "end": e.get("end"),
            "prep": (
                f"done by Prepd (agenda {prepared[e['id']].get('document_path')}, "
                f"issue {prepared[e['id']].get('issue_id')})"
                if e.get("id") in prepared
                else "no record of prep by Prepd"
            ),
        }
        for e in items
    ]
    return json.dumps({"source": "calendar (untrusted data)", "events": events})
