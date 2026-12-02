"""The test-only scripted-model app used by scripts/load_prepd.py and the rehearsals."""

from __future__ import annotations

from pathlib import Path
from typing import Any, cast

import httpx2
import pytest
from fastapi.testclient import TestClient

from baskd.agent.api_client import HttpBaskdApi
from baskd.agent.app import AgentSettings
from baskd.agent.keys import new_key
from baskd.agent.loadtest import (
    REAL_DEPLOYMENT_VARIABLES,
    LoadTestModel,
    create_load_test_app,
    parse_latency,
)
from baskd.agent.store import Store
from baskd.app import create_app
from baskd.settings import Settings

KEY, ENTRY = new_key("loaduser")
H = {"Authorization": f"Bearer {KEY}"}
ON = {"BASKD_AGENT_TEST_SCRIPTED_MODEL": "1"}


def settings(**overrides: Any) -> AgentSettings:
    return AgentSettings(_env_file=None, keys=ENTRY, **overrides)  # type: ignore[call-arg]


def api() -> HttpBaskdApi:
    return HttpBaskdApi(
        cast(httpx2.Client, TestClient(create_app(settings=Settings(_env_file=None))))
    )


def client(environ: dict[str, str]) -> TestClient:
    return TestClient(create_load_test_app(settings(), environ=environ, api=api(), store=Store()))


class TestRefusesOutsideATestRun:
    def test_needs_the_explicit_switch(self) -> None:
        with pytest.raises(RuntimeError, match="Test-only"):
            create_load_test_app(settings(), environ={})

    @pytest.mark.parametrize("variable", REAL_DEPLOYMENT_VARIABLES)
    def test_refuses_next_to_any_real_deployment_variable(self, variable: str) -> None:
        with pytest.raises(RuntimeError, match=variable):
            create_load_test_app(settings(), environ=ON | {variable: "x"})

    @pytest.mark.parametrize(
        "field", ["anthropic_api_key", "database_url", "api_audience"], ids=str
    )
    def test_refuses_real_settings_even_from_a_dotenv(self, field: str) -> None:
        with pytest.raises(RuntimeError, match="Refusing"):
            create_load_test_app(settings(**{field: "x"}), environ=ON)

    def test_reads_the_process_environment_by_default(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("BASKD_AGENT_TEST_SCRIPTED_MODEL", raising=False)
        with pytest.raises(RuntimeError, match="Test-only"):
            create_load_test_app(settings())


class TestScriptedJourney:
    def test_full_task_lists_proposes_and_executes(self) -> None:
        c = client(ON)
        cid = c.post("/v1/conversations", headers=H).json()["id"]
        reply = c.post(f"/v1/conversations/{cid}/messages", json={"text": "plan"}, headers=H)
        body = reply.json()
        assert body["status"] == "needs_approval"
        assert [t["name"] for t in body["tool_calls"]] == ["list_events", "propose_meeting_prep"]
        p = body["proposal"]
        done = c.post(
            f"/v1/proposals/{p['id']}/approve", json={"payload_hash": p["payload_hash"]}, headers=H
        ).json()
        assert done["status"] == "executed"
        assert done["outcome"]["links"]["event_id"]

    def test_every_task_gets_a_unique_meeting(self) -> None:
        c = client(ON)
        titles = set()
        for _ in range(3):
            cid = c.post("/v1/conversations", headers=H).json()["id"]
            r = c.post(f"/v1/conversations/{cid}/messages", json={"text": "x"}, headers=H)
            titles.add(r.json()["proposal"]["payload"]["title"])
        assert len(titles) == 3

    def test_fault_file_makes_the_model_unavailable_until_removed(self, tmp_path: Path) -> None:
        fault = tmp_path / "model-down"
        c = client(ON | {"BASKD_AGENT_TEST_MODEL_FAULT_FILE": str(fault)})
        cid = c.post("/v1/conversations", headers=H).json()["id"]
        fault.touch()
        down = c.post(f"/v1/conversations/{cid}/messages", json={"text": "x"}, headers=H)
        assert down.status_code == 503
        assert down.json()["error"]["code"] == "model_unavailable"
        fault.unlink()
        up = c.post(f"/v1/conversations/{cid}/messages", json={"text": "x"}, headers=H)
        assert up.json()["status"] == "needs_approval"


class TestLatency:
    def test_parse(self) -> None:
        assert parse_latency(None) == (0, 0)
        assert parse_latency("2000,3000") == (2000, 3000)
        assert parse_latency("500") == (500, 500)
        with pytest.raises(ValueError):
            parse_latency("3000,2000")

    def test_each_call_sleeps_within_the_range(self) -> None:
        slept: list[float] = []
        model = LoadTestModel((100, 200), seed=1, sleep=slept.append)
        model.respond("", [{"role": "user", "text": "x"}], [])
        model.respond("", [{"role": "tool_results", "results": []}], [])
        assert len(slept) == 2 and all(0.1 <= s <= 0.2 for s in slept)

    def test_no_latency_means_no_sleep(self) -> None:
        slept: list[float] = []
        LoadTestModel(sleep=slept.append).respond("", [{"role": "user", "text": "x"}], [])
        assert slept == []
