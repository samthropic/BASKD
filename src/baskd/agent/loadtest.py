"""TEST ONLY: the agent service with a scripted model, for local load tests and rehearsals.

Run it next to a memory-provider API (docs/READINESS.md §2)::

    BASKD_AGENT_TEST_SCRIPTED_MODEL=1 BASKD_AGENT_KEYS=... \\
        uvicorn baskd.agent.loadtest:create_load_test_app --factory --port 8001

The deployed service never uses this module (Terraform starts ``baskd.agent.app``). It refuses
to start unless ``BASKD_AGENT_TEST_SCRIPTED_MODEL=1``, and refuses whenever a setting that only a
real deployment has is present: a Claude API key, a database URL, an API audience (identity
tokens) or Cloud Run's ``K_SERVICE``. So it cannot be pointed at real users' state or spend money.

The model behaves like the measured Claude runs (docs/product/eval/after-prep-field.json): two
calls per turn, ``list_events`` then ``propose_meeting_prep``, each taking a configurable time.

- ``BASKD_AGENT_TEST_MODEL_LATENCY_MS="2000,3000"``: each call sleeps a uniform random time in
  that range (default ``0,0``).
- ``BASKD_AGENT_TEST_MODEL_FAULT_FILE=/path``: while that file exists every call raises
  :class:`ModelUnavailable`, so a rehearsal can take the model down and bring it back without a
  restart.
"""

from __future__ import annotations

import os
import random
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path

from fastapi import FastAPI

from baskd.agent.api_client import BaskdApi
from baskd.agent.app import AgentSettings, create_agent_app
from baskd.agent.model import Message, ModelReply, ModelUnavailable, ToolCall, ToolSpec
from baskd.agent.store import Store

ENABLE = "BASKD_AGENT_TEST_SCRIPTED_MODEL"
LATENCY = "BASKD_AGENT_TEST_MODEL_LATENCY_MS"
FAULT_FILE = "BASKD_AGENT_TEST_MODEL_FAULT_FILE"

#: Present only in a real deployment. Any of them set: refuse to start.
REAL_DEPLOYMENT_VARIABLES = (
    "BASKD_AGENT_ANTHROPIC_API_KEY",
    "BASKD_AGENT_DATABASE_URL",
    "BASKD_AGENT_API_AUDIENCE",
    "K_SERVICE",
)


class LoadTestModel:
    """Two calls per turn, like the real model on a supported request.

    A turn that starts with the user's message gets ``list_events`` for the next week; the
    call after the tool results gets a ``propose_meeting_prep`` with a unique title, so no two
    tasks collide in the approval's duplicate check.
    """

    name = "scripted-loadtest"

    def __init__(
        self,
        latency_ms: tuple[int, int] = (0, 0),
        fault_file: Path | None = None,
        *,
        seed: int | None = None,
        sleep: Callable[[float], None] = time.sleep,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._latency = latency_ms
        self._fault_file = fault_file
        self._random = random.Random(seed)
        self._sleep = sleep
        self._now = now

    def respond(
        self, system: str, history: Sequence[Message], tools: Sequence[ToolSpec]
    ) -> ModelReply:
        if self._fault_file is not None and self._fault_file.exists():
            raise ModelUnavailable("fault injected by the load-test model")
        low, high = self._latency
        if high > 0:
            self._sleep(self._random.uniform(low, high) / 1000)
        call_id = uuid.uuid4().hex[:12]
        now = self._now()
        if history and history[-1]["role"] == "user":
            window = {
                "window_start": now.isoformat(),
                "window_end": (now + timedelta(days=7)).isoformat(),
            }
            return ModelReply(
                tool_calls=[ToolCall(call_id, "list_events", window)], stop="tool_use"
            )
        start = (now + timedelta(days=7, minutes=self._random.randrange(0, 60 * 24 * 21))).replace(
            second=0, microsecond=0
        )
        prep = {
            "title": f"Load test {call_id}",
            "start": start.isoformat(),
            "end": (start + timedelta(minutes=30)).isoformat(),
            "agenda": "1. Goals\n2. Risks\n3. Next steps",
            "event_id": "",
        }
        return ModelReply(
            text="I propose a meeting.",
            tool_calls=[ToolCall(call_id, "propose_meeting_prep", prep)],
            stop="tool_use",
        )


def parse_latency(value: str | None) -> tuple[int, int]:
    """``"2000,3000"`` → ``(2000, 3000)``; unset → ``(0, 0)``."""
    if not value:
        return (0, 0)
    low, _, high = value.partition(",")
    bounds = (int(low), int(high or low))
    if bounds[0] < 0 or bounds[1] < bounds[0]:
        raise ValueError(f"{LATENCY} must be 'min,max' milliseconds with 0 <= min <= max")
    return bounds


def create_load_test_app(
    settings: AgentSettings | None = None,
    *,
    environ: Mapping[str, str] | None = None,
    api: BaskdApi | None = None,
    store: Store | None = None,
) -> FastAPI:
    """The agent app with :class:`LoadTestModel`. Refuses anything that looks deployed."""
    env = os.environ if environ is None else environ
    if env.get(ENABLE) != "1":
        raise RuntimeError(f"Test-only app: set {ENABLE}=1 to run it locally")
    settings = settings if settings is not None else AgentSettings()
    present = [name for name in REAL_DEPLOYMENT_VARIABLES if env.get(name)]
    if settings.anthropic_api_key or settings.database_url or settings.api_audience:
        present.append("a real model key, database URL or API audience in the settings")
    if present:
        raise RuntimeError(
            "Refusing to start the test-only scripted model next to real deployment settings: "
            + ", ".join(present)
        )
    fault = env.get(FAULT_FILE)
    model = LoadTestModel(parse_latency(env.get(LATENCY)), Path(fault) if fault else None)
    return create_agent_app(settings, model=model, api=api, store=store)
