"""Per-user provider selection for the API service in ``user`` mode.

Given the acting user from a verified assertion, :class:`UserAccess` asks
:class:`~baskd.connections.service.ConnectionService` for that user's token and builds a
provider around it for this one request. There is no cache of provider objects keyed by
anything but the account, and no path from here to the shared developer credentials: in
``user`` mode they are not even loaded.

When a provider refuses a user's token mid-request, the connection is marked
``needs_attention`` and the caller gets ``provider_reconnect_required``. Work already done by
earlier workflow steps is kept and reported as usual.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, Protocol, cast

from cloud_storage_api import DocumentStorage
from issue_tracker_contract import IssueProvider

from baskd.connections.service import PROVIDERS, Access, ConnectionService
from baskd.contract import ContractCalendarService
from baskd.errors import (
    CalendarError,
    ProviderAuthError,
    ProviderNotConnected,
    ProviderReconnectRequired,
)
from baskd.identity import ActingUser
from baskd.ports import CalendarProvider
from baskd.providers.memory import InMemoryCalendarProvider
from baskd.settings import Settings
from baskd.workflow.composition import build_user_issues, build_user_storage
from baskd.workflow.controlled import (
    FailingDocumentStorage,
    FailingIssueProvider,
    InMemoryDocumentStorage,
    InMemoryIssueProvider,
)
from baskd.workflow.meeting_prep import MeetingPrep


class UserProviders(Protocol):
    """Builds one user's provider objects from that user's :class:`Access`."""

    def calendar(self, access: Access) -> CalendarProvider: ...

    def storage(self, access: Access) -> DocumentStorage: ...

    def issues(self, access: Access) -> IssueProvider: ...


class ConfiguredUserProviders:
    """The implementations the settings name, each built around the user's own token.

    ``memory`` implementations are kept per account for the life of the process (local runs
    and tests); they still require a connection, so the flows can be exercised end to end.
    """

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._calendars: dict[str, InMemoryCalendarProvider] = {}
        self._storages: dict[str, InMemoryDocumentStorage] = {}
        self._issues: dict[str, InMemoryIssueProvider] = {}

    def calendar(self, access: Access) -> CalendarProvider:
        if self._settings.provider == "google":
            # Imported lazily so running with the fake never touches the Google SDK.
            from baskd.providers.google import GoogleCalendarProvider

            return GoogleCalendarProvider.for_user(
                access.token, timeout_seconds=self._settings.google_timeout_seconds
            )
        return self._calendars.setdefault(access.account_id, InMemoryCalendarProvider())

    def storage(self, access: Access) -> DocumentStorage:
        choice = self._settings.workflow_storage
        if choice == "memory":
            return self._storages.setdefault(access.account_id, InMemoryDocumentStorage())
        if choice == "failing":
            return FailingDocumentStorage()
        return build_user_storage(self._settings, access.token)

    def issues(self, access: Access) -> IssueProvider:
        choice = self._settings.workflow_issues
        if choice == "memory":
            return self._issues.setdefault(access.account_id, InMemoryIssueProvider())
        if choice == "failing":
            return FailingIssueProvider()
        return build_user_issues(
            self._settings,
            api_key=self._settings.trello_api_key or "",
            token=access.token,
            list_id=str(access.settings.get("list_id", "")),
        )


class UserAccess:
    def __init__(self, connections: ConnectionService, providers: UserProviders) -> None:
        self.connections = connections
        self._providers = providers

    def calendar(self, user: ActingUser) -> CalendarProvider:
        """The user's own calendar, or ``provider_not_connected``."""
        access = self.connections.access(user.account_id, "google")
        provider = self._providers.calendar(access)
        return cast(
            CalendarProvider,
            _ReportsRefusal(provider, lambda: self.refused(user.account_id, "google")),
        )

    def meeting_prep(self, user: ActingUser) -> MeetingPrep:
        """The workflow over the user's three connections; all must exist before step one."""
        missing = self.connections.missing(user.account_id, PROVIDERS)
        if missing:
            raise ProviderNotConnected(missing)
        google, dropbox, trello = (
            self.connections.access(user.account_id, provider) for provider in PROVIDERS
        )
        return MeetingPrep(
            ContractCalendarService(self._providers.calendar(google)),
            self._providers.storage(dropbox),
            self._providers.issues(trello),
        )

    def refused(self, account_id: str, provider: str) -> CalendarError:
        """Record that ``provider`` rejected this user's token; returns what to raise."""
        detail = "the provider no longer accepts the stored access"
        self.connections.needs_attention(account_id, provider, detail)
        return ProviderReconnectRequired(provider, detail)


class _ReportsRefusal:
    """Passes calls through; a provider auth failure becomes "reconnect this provider"."""

    def __init__(self, provider: CalendarProvider, refused: Callable[[], CalendarError]) -> None:
        self._provider = provider
        self._refused = refused

    def __getattr__(self, attribute: str) -> Any:
        target = getattr(self._provider, attribute)
        if not callable(target):
            return target

        def call(*args: Any, **kwargs: Any) -> Any:
            try:
                return cast(Callable[..., Any], target)(*args, **kwargs)
            except ProviderAuthError:
                raise self._refused() from None

        return call
