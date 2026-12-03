"""Application factory.

``create_app()`` with no arguments reads :class:`~baskd.settings.Settings` from the
environment and builds the configured provider, plus the storage and issue-tracker
implementations the HW3 workflow uses; this is what ``uvicorn --factory`` calls. Tests call
``create_app(settings=..., provider=..., storage=..., issues=...)`` to inject fakes.

``BASKD_AUTH_MODE=user`` (Level 4) builds none of those shared providers. Every ``/events``,
``/workflows`` and ``/connections`` request must then carry a user assertion signed by the
agent service, and runs on that user's own provider connections
(:mod:`baskd.user_access`). Tests inject ``user_access=...``.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import cast

from cloud_storage_api import DocumentStorage
from fastapi import FastAPI
from issue_tracker_contract import IssueProvider

from baskd import __version__
from baskd.api import connections, events, health, workflows
from baskd.api.errors import register_error_handlers
from baskd.api.request_log import observe_request
from baskd.body_limit import BodyLimit
from baskd.connections.service import ConnectionService
from baskd.connections.store import ConnectionStore
from baskd.connections.vault import TokenCipher
from baskd.contract import ContractCalendarService
from baskd.identity import AssertionVerifier
from baskd.oauth_client import DROPBOX, GOOGLE, OAuthCodeClient
from baskd.ports import CalendarProvider
from baskd.providers import build_provider
from baskd.settings import Settings
from baskd.telemetry import configure_telemetry, release_of
from baskd.user_access import ConfiguredUserProviders, UserAccess
from baskd.workflow.composition import build_issues, build_storage
from baskd.workflow.meeting_prep import MeetingPrep

logger = logging.getLogger(__name__)

DESCRIPTION = """\
A small calendar service in front of a real calendar provider.

* All timestamps you send must include a UTC offset (`Z` or `+hh:mm`); all timestamps
  you receive are UTC.
* Every error response has the shape `{"error": {"code": ..., "message": ...}}`.
* Listing uses *overlap* semantics: an event is returned when `event.end > from` and
  `event.start < to`.
"""


def create_app(
    settings: Settings | None = None,
    provider: CalendarProvider | None = None,
    storage: DocumentStorage | None = None,
    issues: IssueProvider | None = None,
    user_access: UserAccess | None = None,
) -> FastAPI:
    settings = settings if settings is not None else Settings()
    configure_telemetry(settings)
    per_user = settings.auth_mode == "user"
    if per_user:
        # No shared developer account is built, so there is nothing to fall back to.
        if provider is None:
            provider = cast(CalendarProvider, PerUserCalendar(settings.provider))
        user_access = user_access if user_access is not None else build_user_access(settings)
    else:
        provider = provider if provider is not None else build_provider(settings)
        storage = storage if storage is not None else build_storage(settings)
        issues = issues if issues is not None else build_issues(settings)
        user_access = None
    service_provider: CalendarProvider = provider

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        logger.info(
            "BASK'D %s starting with provider=%s workflow_storage=%s workflow_issues=%s",
            release_of(settings),
            service_provider.name,
            settings.workflow_storage,
            settings.workflow_issues,
        )
        yield
        logger.info("BASK'D stopping")

    app = FastAPI(
        title="BASK'D Calendar API",
        version=__version__,
        description=DESCRIPTION,
        lifespan=lifespan,
        # FastAPI's own spans record the raw path and query (event ids, time windows) and
        # would start a second trace; api/request_log.py makes the server span instead.
        telemetry={
            "tracing": False,
            "metrics": False,
            "logs": False,
            "operation_spans": False,
            "auto_configure": False,
        },
    )
    app.state.settings = settings
    app.state.provider = service_provider
    app.state.storage = storage
    app.state.issues = issues
    # The workflow reaches our calendar through the shared contract, like any other team would.
    if storage is not None and issues is not None:
        app.state.meeting_prep = MeetingPrep(
            ContractCalendarService(service_provider), storage, issues
        )
    app.state.user_access = user_access
    app.state.assertion_verifier = (
        AssertionVerifier(settings.assertion_public_key or "") if per_user else None
    )
    app.state.release = release_of(settings)
    app.middleware("http")(observe_request)
    app.add_middleware(BodyLimit, max_bytes=settings.max_body_bytes)
    register_error_handlers(app)
    app.include_router(health.router)
    app.include_router(events.router)
    app.include_router(workflows.router)
    app.include_router(connections.router)
    return app


class PerUserCalendar:
    """Stands where the shared provider would be in ``user`` mode, for ``/health`` and ``/ready``.

    It holds no credentials and refuses every calendar operation: a request reaches a real
    calendar only through :class:`~baskd.user_access.UserAccess`, with a verified user.
    """

    def __init__(self, implementation: str) -> None:
        self.name = f"per-user:{implementation}"

    def check_ready(self) -> None:
        """Nothing to probe: readiness of a user's calendar depends on that user's connection."""

    def __getattr__(self, attribute: str) -> object:
        raise RuntimeError(f"no shared calendar exists in user mode ({attribute})")


def build_user_access(settings: Settings) -> UserAccess:
    """The connection store, cipher and OAuth clients ``user`` mode runs on. No network call."""
    cipher = TokenCipher(
        settings.token_encryption_keys.get_secret_value() if settings.token_encryption_keys else ""
    )
    google = dropbox = None
    if settings.google_oauth_client_id and settings.google_oauth_client_secret:
        google = OAuthCodeClient(
            GOOGLE,
            settings.google_oauth_client_id,
            settings.google_oauth_client_secret.get_secret_value(),
            settings.oauth_redirect_uri,
        )
    if settings.dropbox_app_key and settings.dropbox_app_secret:
        dropbox = OAuthCodeClient(
            DROPBOX,
            settings.dropbox_app_key,
            settings.dropbox_app_secret.get_secret_value(),
            settings.oauth_redirect_uri,
        )
    service = ConnectionService(
        ConnectionStore(settings.connections_location()),
        cipher,
        google=google,
        dropbox=dropbox,
        trello_api_key=settings.trello_api_key,
    )
    return UserAccess(service, ConfiguredUserProviders(settings))
