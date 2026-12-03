"""Load test for the Prepd agent service: N users doing the real journey for a fixed time.

Each virtual user repeats the CLI journey (clients/prepd/src/prepd/cli.py) on a fixed pace:

    POST /v1/conversations                      create_conversation
    POST /v1/conversations/{id}/messages        send_message   (= time to the agent's reply)
    GET  /v1/proposals/{id}                     get_proposal   (the CLI's "show")
    ... human review: --approval-wait seconds, polling GET /v1/proposals/{id} ...
    POST /v1/proposals/{id}/approve             approve        (= approval execution)
    GET  /v1/proposals/{id}                     get_proposal   (verify: executed, outcome ok)

Between tasks a user keeps polling its latest proposal every --poll-interval seconds, like a
status watcher. Retryable answers to create/message are retried up to --retries times.

Reported separately: per-operation p50/p95/p99 (all answers, and successes only), timeouts,
unexpected errors, deliberate rejections (429, 503 agent_disabled/writes_disabled), incoming
and completed RPS, tasks started/completed per minute, in-flight tasks and agent turns, task
completion time excluding the approval wait, and how many tasks were verified correct.

    # keys: the server gets the hashes, the load test gets the keys (never commit the file)
    python scripts/load_prepd.py keygen --users 10 --out /tmp/prepd-load-keys.tsv
    python scripts/load_prepd.py run --url http://127.0.0.1:8001 \\
        --keys /tmp/prepd-load-keys.tsv --users 10 --duration 900 --out docs/readiness/run

Use it against the local scripted-model setup in docs/READINESS.md §2. Pointing it at the
deployed service spends real model money and writes to shared provider accounts; that run
needs the owner's agreement and its own keys (docs/READINESS.md §2.4).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import sys
import time
from collections import Counter, defaultdict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import httpx2

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

#: Deliberate refusals: the service chose not to do the work (and said so), not a failure.
DELIBERATE_CODES = {"agent_disabled", "writes_disabled"}
RETRYABLE_STATUSES = {429, 502, 503, 504}
LATENCY_KEYS = ("p50_ms", "p95_ms", "p99_ms", "max_ms")


@dataclass
class Sample:
    t: float  # seconds since the test started, when the request was sent
    op: str
    latency: float
    outcome: str  # ok | timeout | error | rate_limited | rejected
    code: str = ""


@dataclass
class Task:
    user: int
    started: float
    ended: float | None = None
    approval_wait: float = 0.0
    first_reply: float | None = None
    result: str = "running"  # correct | incorrect | failed:<step>:<code>
    proposal_id: str = ""


@dataclass
class Run:
    t0: float
    samples: list[Sample] = field(default_factory=list)
    tasks: list[Task] = field(default_factory=list)
    in_flight_tasks: int = 0
    in_flight_turns: int = 0
    gauges: list[tuple[float, int, int]] = field(default_factory=list)
    next_slot: int = 0

    def now(self) -> float:
        return time.monotonic() - self.t0


@dataclass(frozen=True)
class Config:
    url: str
    users: int
    duration: float
    task_interval: float
    poll_interval: float
    approval_wait: float
    ramp: float
    timeout: float
    turn_timeout: float
    retries: int
    bucket: float
    verify_api: str | None
    slots_from: date | None = None


Response = tuple[int, dict[str, Any]]


async def call(
    run: Run,
    client: httpx2.AsyncClient,
    op: str,
    method: str,
    path: str,
    key: str,
    body: dict[str, Any] | None = None,
    timeout: float | None = None,
) -> Response | None:
    """One request, recorded. Returns (status, json) or None on timeout/transport error."""
    sent = run.now()
    started = time.monotonic()
    try:
        response = await client.request(
            method,
            path,
            json=body,
            headers={"Authorization": f"Bearer {key}"},
            timeout=timeout if timeout is not None else client.timeout,
        )
    except httpx2.TimeoutException:
        run.samples.append(Sample(sent, op, time.monotonic() - started, "timeout", "timeout"))
        return None
    except httpx2.HTTPError as error:
        run.samples.append(
            Sample(sent, op, time.monotonic() - started, "error", type(error).__name__)
        )
        return None
    latency = time.monotonic() - started
    try:
        data: dict[str, Any] = response.json()
    except ValueError:
        data = {}
    status = response.status_code
    code = str((data.get("error") or {}).get("code", "")) if status >= 400 else ""
    if status < 400:
        outcome = "ok"
    elif status == 429:
        outcome, code = "rate_limited", code or "429"
    elif status == 503 and code in DELIBERATE_CODES:
        outcome = "rejected"
    else:
        outcome, code = "error", code or str(status)
    run.samples.append(Sample(sent, op, latency, outcome, code))
    return status, data


async def with_retries(
    attempt: Callable[[], Awaitable[Response | None]], retries: int
) -> Response | None:
    result = await attempt()
    for n in range(retries):
        if result is not None and result[0] not in RETRYABLE_STATUSES:
            break
        retryable = result is None or bool(result[1].get("error", {}).get("retryable", True))
        if not retryable:
            break
        await asyncio.sleep(2.0 * (n + 1))
        result = await attempt()
    return result


async def poll_until(
    run: Run, client: httpx2.AsyncClient, cfg: Config, key: str, proposal_id: str, until: float
) -> None:
    while proposal_id and run.now() < until:
        await asyncio.sleep(min(cfg.poll_interval, max(0.0, until - run.now())))
        if run.now() < until:
            await call(run, client, "get_proposal", "GET", f"/v1/proposals/{proposal_id}", key)


async def one_task(
    run: Run,
    client: httpx2.AsyncClient,
    api: httpx2.AsyncClient | None,
    cfg: Config,
    user: int,
    key: str,
) -> Task:
    task = Task(user, run.now())
    run.tasks.append(task)
    run.in_flight_tasks += 1
    try:
        await _journey(run, client, api, cfg, key, task)
    finally:
        task.ended = run.now()
        run.in_flight_tasks -= 1
    return task


async def _journey(
    run: Run,
    client: httpx2.AsyncClient,
    api: httpx2.AsyncClient | None,
    cfg: Config,
    key: str,
    task: Task,
) -> None:
    created = await with_retries(
        lambda: call(run, client, "create_conversation", "POST", "/v1/conversations", key),
        cfg.retries,
    )
    if created is None or created[0] != 201:
        task.result = f"failed:create:{_code(created)}"
        return
    cid = created[1]["id"]

    async def message() -> Response | None:
        run.in_flight_turns += 1
        try:
            return await call(
                run,
                client,
                "send_message",
                "POST",
                f"/v1/conversations/{cid}/messages",
                key,
                {"text": request_text(run, cfg)},
                timeout=cfg.turn_timeout,
            )
        finally:
            run.in_flight_turns -= 1

    asked = time.monotonic()
    replied = await with_retries(message, cfg.retries)
    if replied is None or replied[0] != 200:
        task.result = f"failed:message:{_code(replied)}"
        return
    task.first_reply = time.monotonic() - asked
    proposal = replied[1].get("proposal")
    if replied[1].get("status") != "needs_approval" or not proposal:
        task.result = f"failed:message:{replied[1].get('status')}"
        return
    task.proposal_id = pid = proposal["id"]
    await call(run, client, "get_proposal", "GET", f"/v1/proposals/{pid}", key)

    wait_start = run.now()
    await poll_until(run, client, cfg, key, pid, wait_start + cfg.approval_wait)
    task.approval_wait = run.now() - wait_start

    approved = await call(
        run,
        client,
        "approve",
        "POST",
        f"/v1/proposals/{pid}/approve",
        key,
        {"payload_hash": proposal["payload_hash"]},
        timeout=cfg.turn_timeout,
    )
    # Approval is not retried blindly: the verify read below says what actually happened.
    checked = await call(run, client, "get_proposal", "GET", f"/v1/proposals/{pid}", key)
    if approved is None or approved[0] != 200:
        status = checked[1].get("status") if checked and checked[0] == 200 else "unknown"
        task.result = f"failed:approve:{_code(approved)}:{status}"
        return
    task.result = await _verify(checked, proposal, api)


#: Default request: fine for the scripted model, which ignores it.
FIXED_REQUEST = "Set up sprint planning next Tuesday 10am for 30 minutes"


def request_text(run: Run, cfg: Config) -> str:
    """What a task asks for. With ``slots_from`` every task gets its own title and free
    half-hour (weekdays 9:00-17:00 from that date), so a real model and a real calendar see
    distinct requests instead of one duplicate; titles start with "Load test" for cleanup."""
    if cfg.slots_from is None:
        return FIXED_REQUEST
    n = run.next_slot
    run.next_slot += 1
    day, slot = cfg.slots_from, n
    while True:
        if day.weekday() < 5:
            if slot < 16:
                break
            slot -= 16
        day += timedelta(days=1)
    minutes = 9 * 60 + 30 * slot
    return (
        f"Create a 30-minute meeting titled 'Load test #{n + 1}' on {day:%A %B %d, %Y} at "
        f"{minutes // 60:02d}:{minutes % 60:02d} Eastern time. No attendees."
    )


async def _verify(
    checked: Response | None, proposal: dict[str, Any], api: httpx2.AsyncClient | None
) -> str:
    """Correct = executed, outcome ok with an event id, and (if we can read the API) the event
    exists with the proposed title."""
    if checked is None or checked[0] != 200:
        return "incorrect:unreadable"
    body = checked[1]
    outcome = body.get("outcome") or {}
    event_id = (outcome.get("links") or {}).get("event_id")
    if body.get("status") != "executed" or not outcome.get("ok") or not event_id:
        return f"incorrect:{body.get('status')}"
    if api is not None:
        event = await api.get(f"/events/{event_id}")
        if event.status_code != 200 or event.json().get("title") != proposal["payload"]["title"]:
            return "incorrect:event_missing"
    return "correct"


def _code(result: Response | None) -> str:
    if result is None:
        return "no_answer"
    return str((result[1].get("error") or {}).get("code", result[0]))


async def virtual_user(
    run: Run,
    client: httpx2.AsyncClient,
    api: httpx2.AsyncClient | None,
    cfg: Config,
    user: int,
    key: str,
) -> None:
    next_start = cfg.ramp * user / max(cfg.users, 1)
    last_proposal = ""
    while True:
        await asyncio.sleep(max(0.0, min(next_start, cfg.duration) - run.now()))
        if run.now() >= cfg.duration:
            return
        next_start += cfg.task_interval
        task = await one_task(run, client, api, cfg, user, key)
        last_proposal = task.proposal_id or last_proposal
        await poll_until(run, client, cfg, key, last_proposal, min(next_start, cfg.duration))


async def sample_gauges(run: Run, stop: asyncio.Event) -> None:
    while not stop.is_set():
        run.gauges.append((run.now(), run.in_flight_tasks, run.in_flight_turns))
        await asyncio.sleep(1.0)


async def execute(cfg: Config, keys: list[str]) -> Run:
    limits = httpx2.Limits(max_connections=cfg.users * 3 + 10)
    async with httpx2.AsyncClient(base_url=cfg.url, limits=limits, timeout=cfg.timeout) as client:
        api = httpx2.AsyncClient(base_url=cfg.verify_api) if cfg.verify_api else None
        run = Run(time.monotonic())
        stop = asyncio.Event()
        gauges = asyncio.create_task(sample_gauges(run, stop))
        try:
            await asyncio.gather(
                *(
                    virtual_user(run, client, api, cfg, i, keys[i % len(keys)])
                    for i in range(cfg.users)
                )
            )
        finally:
            stop.set()
            await gauges
            if api is not None:
                await api.aclose()
        return run


# Reporting ---------------------------------------------------------------------------------


def percentile(values: list[float], p: float) -> float | None:
    """Nearest-rank percentile; None for no data."""
    if not values:
        return None
    ordered = sorted(values)
    return ordered[max(0, math.ceil(p / 100 * len(ordered)) - 1)]


def _ms(value: float | None) -> int | None:
    return None if value is None else round(value * 1000)


def latency_summary(values: list[float]) -> dict[str, Any]:
    return {
        "n": len(values),
        "p50_ms": _ms(percentile(values, 50)),
        "p95_ms": _ms(percentile(values, 95)),
        "p99_ms": _ms(percentile(values, 99)),
        "max_ms": _ms(max(values) if values else None),
    }


def summarize(run: Run, cfg: Config) -> dict[str, Any]:
    elapsed = max(run.now(), 1e-9)
    by_op: dict[str, list[Sample]] = defaultdict(list)
    for s in run.samples:
        by_op[s.op].append(s)
    operations = {}
    for op, samples in sorted(by_op.items()):
        outcomes = Counter(s.outcome for s in samples)
        operations[op] = {
            "requests": len(samples),
            "ok": outcomes["ok"],
            "timeouts": outcomes["timeout"],
            "errors": outcomes["error"],
            "rate_limited": outcomes["rate_limited"],
            "rejected": outcomes["rejected"],
            "error_codes": dict(Counter(s.code for s in samples if s.outcome != "ok")),
            "latency_all": latency_summary([s.latency for s in samples]),
            "latency_ok": latency_summary([s.latency for s in samples if s.outcome == "ok"]),
        }
    reads = [s for s in run.samples if s.op in ("get_proposal", "create_conversation")]
    finished = [t for t in run.tasks if t.ended is not None]
    correct = [t for t in finished if t.result == "correct"]
    active = [t.ended - t.started - t.approval_wait for t in correct if t.ended is not None]
    eligible = [s for s in run.samples if s.outcome not in ("rate_limited", "rejected")]
    bad = [s for s in eligible if s.outcome in ("error", "timeout")]
    minutes = elapsed / 60
    return {
        "config": cfg.__dict__,
        "elapsed_s": round(elapsed, 1),
        "requests": len(run.samples),
        "rps_incoming": round(len(run.samples) / elapsed, 2),
        "rps_completed": round(sum(s.outcome == "ok" for s in run.samples) / elapsed, 2),
        "unexpected_failure_ratio": round(len(bad) / max(len(eligible), 1), 4),
        "eligible_requests": len(eligible),
        "rate_limited": sum(s.outcome == "rate_limited" for s in run.samples),
        "rejected": sum(s.outcome == "rejected" for s in run.samples),
        "ordinary_reads": latency_summary([s.latency for s in reads if s.outcome == "ok"]),
        "operations": operations,
        "tasks": {
            "started": len(run.tasks),
            "finished": len(finished),
            "correct": len(correct),
            "correct_ratio": round(len(correct) / max(len(finished), 1), 4),
            "started_per_min": round(len(run.tasks) / minutes, 2),
            "completed_per_min": round(len(correct) / minutes, 2),
            "results": dict(Counter(t.result for t in finished)),
            "first_reply": latency_summary([t.first_reply for t in finished if t.first_reply]),
            "completion_excl_approval_wait": latency_summary(active),
            "mean_approval_wait_s": round(
                sum(t.approval_wait for t in finished) / max(len(finished), 1), 1
            ),
        },
        "in_flight": {
            "tasks_mean": round(sum(g[1] for g in run.gauges) / max(len(run.gauges), 1), 2),
            "tasks_max": max((g[1] for g in run.gauges), default=0),
            "agent_turns_mean": round(sum(g[2] for g in run.gauges) / max(len(run.gauges), 1), 2),
            "agent_turns_max": max((g[2] for g in run.gauges), default=0),
        },
        "timeline": timeline(run, cfg.bucket),
    }


def timeline(run: Run, bucket: float) -> list[dict[str, Any]]:
    rows: dict[int, dict[str, Any]] = {}

    def row(t: float) -> dict[str, Any]:
        i = int(t // bucket)
        return rows.setdefault(
            i,
            {"t_s": round(i * bucket), "requests": 0, "ok": 0, "bad": 0, "rejected": 0}
            | {"tasks_started": 0, "tasks_correct": 0, "tasks_failed": 0, "codes": Counter()},
        )

    for s in run.samples:
        r = row(s.t)
        r["requests"] += 1
        r["ok"] += s.outcome == "ok"
        r["bad"] += s.outcome in ("error", "timeout")
        r["rejected"] += s.outcome in ("rejected", "rate_limited")
        if s.outcome != "ok":
            r["codes"][f"{s.op}:{s.code}"] += 1
    for t in run.tasks:
        row(t.started)["tasks_started"] += 1
        if t.ended is not None:
            key = "tasks_correct" if t.result == "correct" else "tasks_failed"
            row(t.ended)[key] += 1
    return [rows[i] | {"codes": dict(rows[i]["codes"])} for i in sorted(rows)]


def render(summary: dict[str, Any]) -> str:
    c = summary["config"]
    t = summary["tasks"]
    lines = [
        f"Prepd load test: {c['users']} users, {c['duration']:.0f} s, one task per user every "
        f"{c['task_interval']:.0f} s, polling every {c['poll_interval']:.0f} s, approval wait "
        f"{c['approval_wait']:.0f} s, target {c['url']}",
        f"elapsed {summary['elapsed_s']} s; {summary['requests']} requests; incoming "
        f"{summary['rps_incoming']} RPS, completed {summary['rps_completed']} RPS",
        f"unexpected errors+timeouts: {summary['unexpected_failure_ratio']:.2%} of "
        f"{summary['eligible_requests']} eligible requests; rate-limited "
        f"{summary['rate_limited']}; deliberately rejected {summary['rejected']}",
        f"tasks: {t['started']} started ({t['started_per_min']}/min), {t['correct']} correct "
        f"({t['completed_per_min']}/min, {t['correct_ratio']:.2%} of finished); results "
        f"{t['results']}",
        f"in flight: tasks mean {summary['in_flight']['tasks_mean']} max "
        f"{summary['in_flight']['tasks_max']}; agent turns mean "
        f"{summary['in_flight']['agent_turns_mean']} max {summary['in_flight']['agent_turns_max']}",
        "",
        f"{'operation':<34}{'n':>6}{'ok':>6}{'t/o':>5}{'err':>5}{'429':>5}{'rej':>5}"
        f"{'p50':>8}{'p95':>8}{'p99':>8}{'max':>8}  (ms, all answers)",
    ]

    def line(name: str, counts: tuple[Any, ...], lat: dict[str, Any]) -> str:
        n, ok, to, err, rl, rej = counts
        cells = [lat[k] if lat[k] is not None else "-" for k in LATENCY_KEYS]
        head = f"{name:<34}{n:>6}{ok:>6}{to:>5}{err:>5}{rl:>5}{rej:>5}"
        return head + "".join(f"{v:>8}" for v in cells)

    for op, o in summary["operations"].items():
        counts = (o["requests"], o["ok"], o["timeouts"], o["errors"], o["rate_limited"])
        lines.append(line(op, (*counts, o["rejected"]), o["latency_all"]))
    derived = [
        ("ordinary reads (ok only)", summary["ordinary_reads"]),
        ("task: time to first reply", t["first_reply"]),
        ("task: completion excl. approval", t["completion_excl_approval_wait"]),
    ]
    for name, lat in derived:
        lines.append(line(name, (lat["n"], "", "", "", "", ""), lat))
    codes = {op: o["error_codes"] for op, o in summary["operations"].items() if o["error_codes"]}
    if codes:
        lines += ["", f"non-ok answers by code: {json.dumps(codes)}"]
    return "\n".join(lines) + "\n"


# CLI ---------------------------------------------------------------------------------------


def keygen(users: int, out: Path) -> str:
    from baskd.agent.keys import new_key

    pairs = [new_key(f"load{i:03d}") for i in range(users)]
    out.write_text("".join(f"load{i:03d}\t{key}\n" for i, (key, _) in enumerate(pairs)))
    return ",".join(entry for _, entry in pairs)


def read_keys(path: Path) -> list[str]:
    return [line.split("\t")[1].strip() for line in path.read_text().splitlines() if "\t" in line]


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    sub = p.add_subparsers(dest="command", required=True)
    k = sub.add_parser("keygen", help="make N access keys; print BASKD_AGENT_KEYS for the server")
    k.add_argument("--users", type=int, required=True)
    k.add_argument("--out", type=Path, required=True)
    r = sub.add_parser("run", help="run the workload and report")
    r.add_argument("--url", required=True)
    r.add_argument("--keys", type=Path, required=True)
    r.add_argument("--users", type=int, default=10)
    r.add_argument("--duration", type=float, default=900, help="seconds of new work")
    r.add_argument("--task-interval", type=float, default=120, help="s between a user's tasks")
    r.add_argument("--poll-interval", type=float, default=3)
    r.add_argument("--approval-wait", type=float, default=10, help="human review time")
    r.add_argument("--ramp", type=float, default=60, help="spread user starts over this")
    r.add_argument("--timeout", type=float, default=30, help="client timeout, ordinary calls")
    r.add_argument("--turn-timeout", type=float, default=120, help="client timeout, agent turns")
    r.add_argument("--retries", type=int, default=1)
    r.add_argument("--bucket", type=float, default=60, help="timeline bucket in seconds")
    r.add_argument("--verify-api", help="API base URL to read created events back (local only)")
    r.add_argument(
        "--slots-from",
        type=date.fromisoformat,
        help="give each task its own 'Load test #N' half-hour from this date (deployed runs)",
    )
    r.add_argument("--out", type=Path, help="write <out>.json and <out>.txt")
    return p


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    if args.command == "keygen":
        print(keygen(args.users, args.out))
        return 0
    cfg = Config(
        url=args.url,
        users=args.users,
        duration=args.duration,
        task_interval=args.task_interval,
        poll_interval=args.poll_interval,
        approval_wait=args.approval_wait,
        ramp=args.ramp,
        timeout=args.timeout,
        turn_timeout=args.turn_timeout,
        retries=args.retries,
        bucket=args.bucket,
        verify_api=args.verify_api,
        slots_from=args.slots_from,
    )
    run = asyncio.run(execute(cfg, read_keys(args.keys)))
    summary = summarize(run, cfg)
    text = render(summary)
    print(text)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.with_suffix(".json").write_text(json.dumps(summary, indent=2, default=str) + "\n")
        args.out.with_suffix(".txt").write_text(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
