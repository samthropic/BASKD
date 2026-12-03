"""scripts/smoke.py, the deploy workflow's gate, against a fake service in both auth modes."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "smoke.py"
Reply = tuple[int, Any, dict[str, str]]


def load_smoke() -> ModuleType:
    spec = importlib.util.spec_from_file_location("smoke", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["smoke"] = module
    spec.loader.exec_module(module)
    return module


class FakeService:
    """Answers like the API would; records what the smoke check sent."""

    def __init__(self, auth_mode: str, refuses: bool = True) -> None:
        self.auth_mode = auth_mode
        self.refuses = refuses
        self.calls: list[tuple[str, str, dict[str, str]]] = []
        self.events: dict[str, dict[str, Any]] = {}

    def __call__(
        self,
        method: str,
        url: str,
        token: str,
        body: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> Reply:
        path = url.split("http://api", 1)[1]
        self.calls.append((method, path, headers or {}))
        if path == "/health":
            return 200, {"status": "ok", "auth_mode": self.auth_mode}, {}
        if self.auth_mode == "user" and self.refuses:
            return 401, {"error": {"code": "unauthorized", "message": "no assertion"}}, {}
        if method == "POST":
            self.events["e1"] = dict(body or {}, id="e1")
            return 201, self.events["e1"], {"Location": "/events/e1"}
        event_id = path.rsplit("/", 1)[1]
        if method == "DELETE":
            self.events.pop(event_id, None)
            return 204, None, {}
        if event_id not in self.events:
            return 404, {"error": {"code": "not_found"}}, {}
        if method == "PUT":
            self.events[event_id] = dict(body or {}, id=event_id)
        return 200, self.events[event_id], {}


def run(monkeypatch: pytest.MonkeyPatch, service: FakeService) -> int:
    smoke = load_smoke()
    monkeypatch.setattr(smoke, "call", service)
    monkeypatch.setenv("BASKD_SMOKE_TOKEN", "token")
    monkeypatch.setattr(sys, "argv", ["smoke.py", "http://api"])
    return int(smoke.main())


def test_shared_mode_runs_the_event_round_trip(monkeypatch: pytest.MonkeyPatch) -> None:
    service = FakeService("shared")
    assert run(monkeypatch, service) == 0
    methods = [m for m, _, _ in service.calls]
    assert methods == ["GET", "POST", "GET", "PUT", "DELETE", "GET"]
    assert service.events == {}


def test_user_mode_checks_that_unsigned_requests_are_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = FakeService("user")
    assert run(monkeypatch, service) == 0
    posts = [h for m, _, h in service.calls if m == "POST"]
    assert posts == [{}, {"X-Prepd-User-Assertion": "forged.smoke.assertion"}]
    assert service.events == {}


def test_user_mode_fails_if_the_service_acts_without_an_assertion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = FakeService("user", refuses=False)
    assert run(monkeypatch, service) == 1
