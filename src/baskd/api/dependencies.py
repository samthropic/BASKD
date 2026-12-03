"""Dependency injection glue between FastAPI and the provider port.

In ``shared`` mode the concrete provider is chosen once, in :func:`baskd.app.create_app`,
and parked on ``app.state``. In ``user`` mode every request must carry a valid user
assertion (:func:`acting_user`) and gets a provider built around that user's own Google
connection; without a connection the request fails, it never uses anything else.

Routes declare ``provider: Provider`` and receive it per request. Tests pass a fake straight
into ``create_app(provider=...)``; no monkeypatching required.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Annotated, Any, cast

from fastapi import Depends, Request
from starlette.datastructures import State

from baskd.errors import CallerNotAuthenticated, ConnectionsUnavailable
from baskd.identity import HEADER, ActingUser, InvalidAssertion
from baskd.ports import CalendarProvider
from baskd.security_log import security_event


def acting_user(request: Request) -> ActingUser | None:
    """Who this request acts for: ``None`` in ``shared`` mode, a verified user in ``user`` mode.

    The only source is the signed assertion in ``X-Prepd-User-Assertion``. Bodies, query
    strings and other headers are never consulted.
    """
    verifier = getattr(request.app.state, "assertion_verifier", None)
    if verifier is None:
        return None
    try:
        user: ActingUser = verifier.verify(request.headers.get(HEADER))
    except InvalidAssertion as error:
        security_event("api.authenticate", "denied", reason=str(error))
        raise CallerNotAuthenticated() from None
    request.state.acting_user = user
    return user


def required_user(request: Request) -> ActingUser:
    """The acting user, for routes that only exist in ``user`` mode."""
    user = acting_user(request)
    if user is None:
        raise ConnectionsUnavailable(
            "This API runs in shared-account mode; per-user connections are off"
        )
    return user


def get_service_provider(request: Request) -> CalendarProvider:
    """The process-wide provider, for ``/health`` and ``/ready`` (no user involved)."""
    provider = getattr(request.app.state, "provider", None)
    if provider is None:  # pragma: no cover - only reachable if create_app() is bypassed
        raise RuntimeError("No calendar provider configured; build the app with create_app()")
    return cast(CalendarProvider, provider)


def get_provider(request: Request) -> CalendarProvider:
    user = acting_user(request)
    if user is None:
        provider = get_service_provider(request)
    else:
        provider = request.app.state.user_access.calendar(user)
    return cast(CalendarProvider, _RecordsCalls(provider, request.state))


class _RecordsCalls:
    """Passes every call through to the provider, noting on ``request.state`` that it ran.

    Failure logs use the note to say whether the provider was involved: a ``422`` or a
    rejected cursor never reaches it, a ``404`` from the provider does.
    """

    def __init__(self, provider: CalendarProvider, state: State) -> None:
        self._provider = provider
        self._state = state

    def __getattr__(self, attribute: str) -> Any:
        target = getattr(self._provider, attribute)
        if not callable(target):
            return target

        def call(*args: Any, **kwargs: Any) -> Any:
            self._state.provider_called = True
            return cast(Callable[..., Any], target)(*args, **kwargs)

        return call


Provider = Annotated[CalendarProvider, Depends(get_provider)]
ServiceProvider = Annotated[CalendarProvider, Depends(get_service_provider)]
User = Annotated[ActingUser, Depends(required_user)]
