"""What scripts/load_prepd.py asks the agent for, per task (deployed runs need distinct slots)."""

from __future__ import annotations

import importlib.util
import sys
from datetime import date
from pathlib import Path
from types import ModuleType

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "load_prepd.py"


def load_script() -> ModuleType:
    spec = importlib.util.spec_from_file_location("load_prepd", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["load_prepd"] = module
    spec.loader.exec_module(module)
    return module


def config(module: ModuleType, slots_from: date | None) -> object:
    return module.Config(
        url="http://agent",
        users=1,
        duration=1,
        task_interval=1,
        poll_interval=1,
        approval_wait=1,
        ramp=0,
        timeout=1,
        turn_timeout=1,
        retries=0,
        bucket=1,
        verify_api=None,
        slots_from=slots_from,
    )


def test_without_slots_every_task_asks_the_same_thing() -> None:
    m = load_script()
    run, cfg = m.Run(0.0), config(m, None)
    assert m.request_text(run, cfg) == m.request_text(run, cfg) == m.FIXED_REQUEST


def test_slots_are_distinct_weekday_half_hours_titled_for_cleanup() -> None:
    m = load_script()
    run, cfg = m.Run(0.0), config(m, date(2026, 12, 18))  # a Friday
    texts = [m.request_text(run, cfg) for _ in range(17)]
    assert len(set(texts)) == 17
    assert texts[0].startswith("Create a 30-minute meeting titled 'Load test #1'")
    assert "Friday December 18, 2026 at 09:00" in texts[0]
    assert "Friday December 18, 2026 at 16:30" in texts[15]
    # the weekend is skipped
    assert "Monday December 21, 2026 at 09:00" in texts[16]
