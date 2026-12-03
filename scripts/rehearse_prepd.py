"""Local load runs and failure rehearsals for Prepd, with the test-only scripted model.

Starts two local processes and drives them with scripts/load_prepd.py:

- the API service, ``uvicorn baskd.app:create_app`` with ``BASKD_PROVIDER=memory`` and the
  in-memory storage and issue tracker (nothing leaves the machine);
- the agent service, ``uvicorn baskd.agent.loadtest:create_load_test_app`` (refuses to start
  with any real deployment setting), its state in a SQLite file so it survives a restart.

Then, at fixed offsets during the load, it injects one failure and records what users saw::

    python scripts/rehearse_prepd.py baseline --duration 900 --out docs/readiness/baseline
    python scripts/rehearse_prepd.py model_outage --out docs/readiness/rehearsal-model-outage

Scenarios (docs/READINESS.md §5 has the expected and observed results):

    baseline          no fault: the promised workload
    burst             every user starts at once, tasks back to back (overload behaviour)
    model_outage      the model fails every call from 40 s to 80 s (fault file)
    api_down          the API process is killed at 40 s and restarted at 80 s
    provider_failure  the API restarts at 40 s with failing document storage, normal at 80 s
    restart_pending   the agent is SIGKILLed at 45 s while proposals await approval, restarted
    kill_switch       agent restarted with DISABLE_AGENT at 40 s, DISABLE_WRITES at 80 s,
                      neither at 120 s
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
from collections.abc import Awaitable, Callable
from contextlib import suppress
from pathlib import Path
from typing import Any

import httpx2

sys.path.insert(0, str(Path(__file__).resolve().parent))
import load_prepd

ROOT = Path(__file__).resolve().parents[1]


class Stack:
    """The two local services, restartable with different environment variables."""

    def __init__(self, work: Path, api_port: int, agent_port: int, keys_env: str, latency: str):
        self.work = work
        self.api_port, self.agent_port = api_port, agent_port
        self.keys_env, self.latency = keys_env, latency
        self.fault_file = work / "model-down"
        self.db = work / "prepd.sqlite3"
        self.api: subprocess.Popen[bytes] | None = None
        self.agent: subprocess.Popen[bytes] | None = None
        self.events: list[dict[str, Any]] = []
        self.t0 = time.monotonic()

    def log(self, what: str) -> None:
        self.events.append({"t_s": round(time.monotonic() - self.t0, 1), "event": what})
        print(f"[{self.events[-1]['t_s']:>6}s] {what}", flush=True)

    def _clean_env(self) -> dict[str, str]:
        # Never inherit anything that looks like a real deployment or a real credential.
        return {
            k: v
            for k, v in os.environ.items()
            if not k.startswith(("BASKD_", "ANTHROPIC", "GOOGLE", "DROPBOX", "TRELLO", "K_"))
        }

    def start_api(self, **extra: str) -> None:
        env = self._clean_env() | {"BASKD_PROVIDER": "memory", "BASKD_LOG_LEVEL": "WARNING"}
        env |= {f"BASKD_{k.upper()}": v for k, v in extra.items()}
        self.api = self._spawn("baskd.app:create_app", self.api_port, env, "api.log")
        self._wait_healthy(self.api_port)
        self.log(f"API up (memory provider{', ' + str(extra) if extra else ''})")

    def start_agent(self, **extra: str) -> None:
        env = self._clean_env() | {
            "BASKD_AGENT_TEST_SCRIPTED_MODEL": "1",
            "BASKD_AGENT_TEST_MODEL_LATENCY_MS": self.latency,
            "BASKD_AGENT_TEST_MODEL_FAULT_FILE": str(self.fault_file),
            "BASKD_AGENT_KEYS": self.keys_env,
            "BASKD_AGENT_DB_PATH": str(self.db),
            "BASKD_AGENT_API_URL": f"http://127.0.0.1:{self.api_port}",
        }
        env |= {f"BASKD_AGENT_{k.upper()}": v for k, v in extra.items()}
        self.agent = self._spawn(
            "baskd.agent.loadtest:create_load_test_app", self.agent_port, env, "agent.log"
        )
        self._wait_healthy(self.agent_port)
        self.log(f"agent up (scripted model{', ' + str(extra) if extra else ''})")

    def _spawn(self, app: str, port: int, env: dict[str, str], log: str) -> subprocess.Popen[bytes]:
        command = [
            sys.executable,
            "-m",
            "uvicorn",
            app,
            "--factory",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--no-access-log",
        ]
        out = (self.work / log).open("ab")
        return subprocess.Popen(command, env=env, cwd=ROOT, stdout=out, stderr=out)

    def _wait_healthy(self, port: int, limit: float = 30.0) -> None:
        deadline = time.monotonic() + limit
        while time.monotonic() < deadline:
            with suppress(httpx2.HTTPError):
                if httpx2.get(f"http://127.0.0.1:{port}/health", timeout=1).status_code == 200:
                    return
            time.sleep(0.2)
        raise RuntimeError(f"service on port {port} did not become healthy; see {self.work}")

    def stop(self, which: str, sig: int = signal.SIGTERM) -> None:
        proc = self.api if which == "api" else self.agent
        if proc is None:
            return
        proc.send_signal(sig)
        with suppress(subprocess.TimeoutExpired):
            proc.wait(10)
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        name = "SIGKILL" if sig == signal.SIGKILL else "SIGTERM"
        self.log(f"{which} stopped ({name})")

    def close(self) -> None:
        self.stop("agent")
        self.stop("api")


Action = Callable[[Stack], None]


def _touch(stack: Stack) -> None:
    stack.fault_file.touch()
    stack.log("model fault ON (every model call raises ModelUnavailable)")


def _untouch(stack: Stack) -> None:
    stack.fault_file.unlink(missing_ok=True)
    stack.log("model fault OFF")


def _restart_agent(sig: int = signal.SIGTERM, **extra: str) -> Action:
    def act(stack: Stack) -> None:
        stack.stop("agent", sig)
        stack.start_agent(**extra)

    return act


def _restart_api(**extra: str) -> Action:
    def act(stack: Stack) -> None:
        stack.stop("api")
        stack.start_api(**extra)

    return act


#: name -> (load overrides, [(offset s, action)])
SCENARIOS: dict[str, tuple[dict[str, Any], list[tuple[float, Action]]]] = {
    "baseline": ({}, []),
    "burst": ({"ramp": 0, "task_interval": 0, "approval_wait": 2}, []),
    "model_outage": ({}, [(40, _touch), (80, _untouch)]),
    "api_down": ({}, [(40, lambda s: s.stop("api")), (80, lambda s: s.start_api())]),
    "provider_failure": (
        {},
        [(40, _restart_api(workflow_storage="failing")), (80, _restart_api())],
    ),
    "restart_pending": ({"approval_wait": 20}, [(45, _restart_agent(signal.SIGKILL))]),
    "kill_switch": (
        {},
        [
            (40, _restart_agent(disable_agent="true")),
            (80, _restart_agent(disable_writes="true")),
            (120, _restart_agent()),
        ],
    ),
}


async def schedule(stack: Stack, actions: list[tuple[float, Action]], t0: float) -> None:
    for offset, action in actions:
        await asyncio.sleep(max(0.0, t0 + offset - time.monotonic()))
        await asyncio.to_thread(action, stack)


async def drive(cfg: load_prepd.Config, keys: list[str], stack: Stack, actions: Any) -> Any:
    t0 = time.monotonic()
    runner: Awaitable[load_prepd.Run] = load_prepd.execute(cfg, keys)
    run, _ = await asyncio.gather(runner, schedule(stack, actions, t0))
    return run


def stuck_proposals(db: Path) -> dict[str, int]:
    with sqlite3.connect(db) as conn:
        rows = conn.execute("SELECT status, COUNT(*) FROM proposals GROUP BY status").fetchall()
    return {str(status): int(count) for status, count in rows}


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    p.add_argument("scenario", choices=sorted(SCENARIOS))
    p.add_argument("--users", type=int, default=10)
    p.add_argument("--duration", type=float, default=160)
    p.add_argument("--task-interval", type=float, default=30)
    p.add_argument("--poll-interval", type=float, default=3)
    p.add_argument("--approval-wait", type=float, default=10)
    p.add_argument("--ramp", type=float, default=10)
    p.add_argument("--bucket", type=float, default=10)
    p.add_argument("--model-latency-ms", default="2000,3000")
    p.add_argument("--api-port", type=int, default=18000)
    p.add_argument("--agent-port", type=int, default=18001)
    p.add_argument("--out", type=Path, required=True)
    args = p.parse_args(argv)

    overrides, actions = SCENARIOS[args.scenario]
    work = Path(tempfile.mkdtemp(prefix=f"prepd-{args.scenario}-"))
    keys_file = work / "keys.tsv"
    keys_env = load_prepd.keygen(args.users, keys_file)
    stack = Stack(work, args.api_port, args.agent_port, keys_env, args.model_latency_ms)
    settings = {
        "users": args.users,
        "duration": args.duration,
        "task_interval": args.task_interval,
        "poll_interval": args.poll_interval,
        "approval_wait": args.approval_wait,
        "ramp": args.ramp,
        "bucket": args.bucket,
    } | overrides
    cfg = load_prepd.Config(
        url=f"http://127.0.0.1:{args.agent_port}",
        timeout=30,
        turn_timeout=120,
        retries=1,
        verify_api=f"http://127.0.0.1:{args.api_port}",
        **settings,
    )
    try:
        stack.start_api()
        stack.start_agent()
        stack.t0 = time.monotonic()
        stack.log(f"load starts: {args.scenario} {settings}")
        run = asyncio.run(drive(cfg, load_prepd.read_keys(keys_file), stack, actions))
        stack.log("load finished")
    finally:
        stack.close()
    summary = load_prepd.summarize(run, cfg)
    summary["scenario"] = args.scenario
    summary["environment"] = {
        "where": "local, one machine; API memory provider + memory storage/issues",
        "agent": "baskd.agent.loadtest (scripted model), SQLite state, one uvicorn worker",
        "model_latency_ms": args.model_latency_ms,
        "python": sys.version.split()[0],
        "platform": sys.platform,
    }
    summary["injected"] = stack.events
    summary["proposals_by_status_after"] = stuck_proposals(stack.db)
    text = load_prepd.render(summary)
    text += f"\nfault timeline: {json.dumps(stack.events)}\n"
    text += f"proposals by status at the end: {summary['proposals_by_status_after']}\n"
    print(text)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.with_suffix(".json").write_text(json.dumps(summary, indent=2) + "\n")
    args.out.with_suffix(".txt").write_text(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
