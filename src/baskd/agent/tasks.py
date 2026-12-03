"""Background runs: a durable job record, an atomic claim with a lease, and one worker.

A user hands off a request (a turn, or an approval they already made) and leaves. The request
is a row in ``tasks``; nothing about it lives only in memory. A worker claims a row with a
compare-and-set that also sets a lease (``lease_owner``, ``lease_expires_at``), renews the
lease before every model call and calendar read, and writes the result only while it still
holds the lease. If the process dies, the lease runs out and the next worker to poll takes the
row over (``attempts`` goes up). What the takeover does depends on what the dead worker had
already stored, never on what it might have done:

* **Turn**, nothing stored yet: run it again. A turn only reads providers and writes to our
  own database, so a rerun has no external side effect.
* **Turn**, its proposal already stored: finish as ``needs_approval`` with that proposal.
  The model is not called again, so there is no second proposal.
* **Turn**, its messages already stored: finish from them.
* **Approval**, proposal still ``pending``: the write never started; approve normally.
* **Approval**, proposal stuck in ``executing``: the workflow call may have succeeded with
  its answer lost. It is **not** sent again. The calendar is read for an event with the
  proposal's exact title and time (the reconcile-before-create check in
  :mod:`.approvals`), the proposal is recorded as failed and uncertain, and the task reports
  what the check found and what the user must look at.

After ``max_attempts`` takeovers with nothing stored the task fails cleanly. Cancellation sets
a flag; a queued task is cancelled at once, a running turn stops at its next model call or
read, and an approval that already started finishes (cancelling never undoes a change).

A background turn gets the same model, tools and limits as a foreground one (including the
daily token budget), except that its API client refuses writes: background work prepares a
proposal and stops at ``needs_approval``. Executing still takes the user's approval of the
exact payload hash, through :func:`~.approvals.approve` and so its recheck.

Each task records the id and kind of the credential that submitted it (Level 4.1). Every API
call the worker makes for the task carries a user assertion for the task's owner and that
credential, and before each run the credential is checked again: a task whose session or
token was revoked or expired since, or that lost the scope it needs, fails with
``credential_revoked`` and calls nothing.

The tables share :class:`~baskd.agent.store.Store`'s connection and lock, so they work on both
SQLite and PostgreSQL with the same ``?``-placeholder SQL.
"""

from __future__ import annotations

import hashlib
import json
import logging
import threading
import uuid
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from baskd.agent.api_client import ApiError, BaskdApi
from baskd.agent.approvals import ApprovalError, approve, find_existing_event
from baskd.agent.loop import CANCELLED_MESSAGE, Agent, TokenBudgetExceeded
from baskd.agent.model import Message, Model, ModelReply, ModelUnavailable, ToolSpec
from baskd.agent.store import Proposal, Store
from baskd.identity import ActingUser

log = logging.getLogger(__name__)

TaskStatus = Literal[
    "queued", "running", "needs_input", "needs_approval", "done", "failed", "cancelled"
]
TaskKind = Literal["turn", "approve"]
ACTIVE: tuple[str, ...] = ("queued", "running")
SETTLED: tuple[str, ...] = ("needs_input", "needs_approval", "done", "failed", "cancelled")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY, user_id TEXT NOT NULL, conversation_id TEXT NOT NULL,
    kind TEXT NOT NULL, request TEXT NOT NULL, request_hash TEXT NOT NULL,
    idempotency_key TEXT, status TEXT NOT NULL, cancel_requested INTEGER NOT NULL,
    attempts INTEGER NOT NULL, lease_owner TEXT, lease_expires_at TEXT,
    first_started_at TEXT, base_history INTEGER, result TEXT, seen INTEGER NOT NULL,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL, credential_id TEXT,
    credential_kind TEXT);
CREATE UNIQUE INDEX IF NOT EXISTS tasks_idempotency ON tasks (user_id, idempotency_key);
CREATE INDEX IF NOT EXISTS tasks_by_status ON tasks (status, lease_expires_at);
CREATE TABLE IF NOT EXISTS task_events (
    id TEXT PRIMARY KEY, task_id TEXT NOT NULL, at TEXT NOT NULL, kind TEXT NOT NULL,
    detail TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS task_events_by_task ON task_events (task_id, at);
"""

_COLUMNS = (
    "id, user_id, conversation_id, kind, request, status, cancel_requested, attempts, "
    "lease_owner, lease_expires_at, first_started_at, base_history, result, seen, created_at, "
    "updated_at, credential_id, credential_kind"
)


@dataclass
class Task:
    """One handed-off request and where it stands."""

    id: str
    user_id: str
    conversation_id: str
    kind: str
    request: dict[str, Any]
    status: str
    cancel_requested: bool
    attempts: int
    lease_owner: str | None
    lease_expires_at: datetime | None
    first_started_at: datetime | None
    base_history: int | None
    result: dict[str, Any] | None
    seen: bool
    created_at: datetime
    updated_at: datetime
    #: The session, token or operator key that submitted the task (its id, never its secret).
    credential_id: str | None = None
    credential_kind: str | None = None

    @property
    def scope(self) -> str:
        """The credential scope this task needs: ``approve`` to run an approval, else ``chat``."""
        return "approve" if self.kind == "approve" else "chat"

    @property
    def settled(self) -> bool:
        return self.status in SETTLED


class TaskError(Exception):
    """A task request the service refuses, with the API's error envelope fields."""

    def __init__(self, status: int, code: str, message: str, retryable: bool = False) -> None:
        super().__init__(message)
        self.status, self.code, self.message, self.retryable = status, code, message, retryable


class LeaseLost(Exception):
    """Another worker owns the task now (this one was too slow); stop without writing."""


class TaskCancelled(Exception):
    """The user cancelled the running task; stop before the next action."""


def request_hash(kind: str, conversation_id: str | None, request: dict[str, Any]) -> str:
    """What an idempotency key is bound to: the same key with other arguments is refused."""
    canonical = json.dumps(
        {"kind": kind, "conversation_id": conversation_id, "request": request}, sort_keys=True
    )
    return hashlib.sha256(canonical.encode()).hexdigest()


class TaskStore:
    """The ``tasks`` and ``task_events`` tables. Every read for a user filters by user id."""

    def __init__(self, store: Store) -> None:
        self._store = store
        with store._lock:
            for statement in _SCHEMA.split(";"):
                if statement.strip():
                    store._db.execute(statement)

    # Creating and reading ----------------------------------------------------------------

    def create(
        self,
        user_id: str,
        conversation_id: str,
        kind: TaskKind,
        request: dict[str, Any],
        *,
        digest: str,
        idempotency_key: str | None,
        now: datetime,
        credential: ActingUser | None = None,
    ) -> Task:
        """Insert a queued task, or return the one this user already made with this key."""
        tid = uuid.uuid4().hex
        stamp = _ts(now)
        with self._tx() as db:
            db.execute(
                "INSERT INTO tasks VALUES (?, ?, ?, ?, ?, ?, ?, 'queued', 0, 0, NULL, NULL, "
                "NULL, NULL, NULL, 0, ?, ?, ?, ?) ON CONFLICT DO NOTHING",
                (
                    tid,
                    user_id,
                    conversation_id,
                    kind,
                    json.dumps(request),
                    digest,
                    idempotency_key,
                    stamp,
                    stamp,
                    credential.credential_id if credential else None,
                    credential.kind if credential else None,
                ),
            )
        task = self.get(user_id, tid)
        if task is None:  # the idempotency key was taken by a concurrent submission
            existing = self.by_key(user_id, idempotency_key or "", digest)
            assert existing is not None
            return existing
        self.event(tid, "queued", f"{kind} queued", now)
        return task

    def by_key(self, user_id: str, key: str, digest: str) -> Task | None:
        """This user's task for ``key``; ``409`` if the key was used with other arguments."""
        row = self._store._one(
            "SELECT id, request_hash FROM tasks WHERE user_id = ? AND idempotency_key = ?",
            user_id,
            key,
        )
        if row is None:
            return None
        if row[1] != digest:
            raise TaskError(
                409,
                "idempotency_key_reused",
                "This Idempotency-Key was already used for a different request",
            )
        return self.get(user_id, str(row[0]))

    def get(self, user_id: str, task_id: str) -> Task | None:
        """The task, only if ``user_id`` owns it. Another user's id looks like a missing one."""
        row = self._store._one(
            f"SELECT {_COLUMNS} FROM tasks WHERE id = ? AND user_id = ?", task_id, user_id
        )
        return _task(row) if row else None

    def for_user(self, user_id: str, limit: int = 20) -> list[Task]:
        rows = self._store._all(
            f"SELECT {_COLUMNS} FROM tasks WHERE user_id = ? ORDER BY created_at DESC LIMIT ?",
            user_id,
            limit,
        )
        return [_task(r) for r in rows]

    def active_count(self, user_id: str) -> int:
        row = self._store._one(
            "SELECT COUNT(*) FROM tasks WHERE user_id = ? AND status IN ('queued', 'running')",
            user_id,
        )
        return int(row[0]) if row else 0

    def conversation_busy(self, conversation_id: str) -> bool:
        """A turn for this conversation is queued or running (turns must not interleave)."""
        row = self._store._one(
            "SELECT 1 FROM tasks WHERE conversation_id = ? AND kind = 'turn' "
            "AND status IN ('queued', 'running')",
            conversation_id,
        )
        return row is not None

    def mark_seen(self, user_id: str, task_id: str) -> None:
        self._store._run(
            "UPDATE tasks SET seen = 1 WHERE id = ? AND user_id = ? AND status IN "
            "('needs_input', 'needs_approval', 'done', 'failed', 'cancelled')",
            task_id,
            user_id,
        )

    # Claiming and the lease --------------------------------------------------------------

    def claimable(self, now: datetime, limit: int = 5) -> list[str]:
        """Queued tasks, and running ones whose lease ran out (the worker died), oldest first."""
        rows = self._store._all(
            "SELECT id FROM tasks WHERE status = 'queued' "
            "OR (status = 'running' AND lease_expires_at < ?) ORDER BY created_at LIMIT ?",
            _ts(now),
            limit,
        )
        return [str(r[0]) for r in rows]

    def claim(self, task_id: str, owner: str, now: datetime, lease: timedelta) -> Task | None:
        """Atomically take the task for ``owner``. ``None`` if another worker has it."""
        with self._store._lock:
            cursor = self._store._db.execute(
                "UPDATE tasks SET status = 'running', lease_owner = ?, lease_expires_at = ?, "
                "attempts = attempts + 1, first_started_at = COALESCE(first_started_at, ?), "
                "updated_at = ? WHERE id = ? AND (status = 'queued' OR "
                "(status = 'running' AND lease_expires_at < ?))",
                (owner, _ts(now + lease), _ts(now), _ts(now), task_id, _ts(now)),
            )
            won = cursor.rowcount == 1
        if not won:
            return None
        row = self._store._one(f"SELECT {_COLUMNS} FROM tasks WHERE id = ?", task_id)
        assert row is not None
        return _task(row)

    def renew(self, task_id: str, owner: str, now: datetime, lease: timedelta) -> bool:
        """Extend the lease. False if this worker no longer owns the running task."""
        with self._store._lock:
            cursor = self._store._db.execute(
                "UPDATE tasks SET lease_expires_at = ? WHERE id = ? AND lease_owner = ? "
                "AND status = 'running'",
                (_ts(now + lease), task_id, owner),
            )
            return bool(cursor.rowcount == 1)

    def cancel_requested(self, task_id: str) -> bool:
        row = self._store._one("SELECT cancel_requested FROM tasks WHERE id = ?", task_id)
        return bool(row and row[0])

    def set_base_history(self, task_id: str, owner: str, length: int) -> None:
        """Remember how long the conversation was when the turn first started."""
        self._store._run(
            "UPDATE tasks SET base_history = COALESCE(base_history, ?) "
            "WHERE id = ? AND lease_owner = ?",
            length,
            task_id,
            owner,
        )

    def finish(
        self, task_id: str, owner: str, status: str, result: dict[str, Any], now: datetime
    ) -> bool:
        """Store the result, only while ``owner`` still holds the running task."""
        with self._store._lock:
            cursor = self._store._db.execute(
                "UPDATE tasks SET status = ?, result = ?, lease_owner = NULL, "
                "lease_expires_at = NULL, seen = 0, updated_at = ? "
                "WHERE id = ? AND lease_owner = ? AND status = 'running'",
                (status, json.dumps(result), _ts(now), task_id, owner),
            )
            return bool(cursor.rowcount == 1)

    # Cancelling --------------------------------------------------------------------------

    def request_cancel(self, user_id: str, task_id: str, now: datetime) -> str:
        """Flag the task cancelled and return its status afterwards.

        A queued task, or one waiting for the user, is ``cancelled`` at once. A running one
        stays ``running`` with the flag set; its worker stops before its next action. A
        finished task is left as it is. Safe to repeat.
        """
        stamp = _ts(now)
        with self._tx() as db:
            row = db.execute(
                "SELECT status, result FROM tasks WHERE id = ? AND user_id = ?",
                (task_id, user_id),
            ).fetchone()
            if row is None:
                raise TaskError(404, "not_found", "No such task")
            status, previous = str(row[0]), json.loads(row[1]) if row[1] else {}
            if status in ("done", "failed", "cancelled"):
                return status
            # The flag first: a worker that claims the task concurrently sees it.
            db.execute(
                "UPDATE tasks SET cancel_requested = 1, updated_at = ? WHERE id = ?",
                (stamp, task_id),
            )
            immediate = False
            if status != "running":
                note = "Cancelled before it ran." if status == "queued" else "Cancelled."
                result = previous | {"message": f"{note} Nothing was changed."}
                cursor = db.execute(
                    "UPDATE tasks SET status = 'cancelled', result = ?, seen = 0 "
                    "WHERE id = ? AND status = ?",
                    (json.dumps(result), task_id, status),
                )
                # Lost the race to a worker's claim: the flag stops it at its first check.
                immediate = cursor.rowcount == 1
        if immediate:
            self.event(task_id, "cancelled", "cancelled by the user", now)
            return "cancelled"
        self.event(task_id, "cancel_requested", "cancel requested; stops before its next step", now)
        return "running"

    # Progress events ---------------------------------------------------------------------

    def event(self, task_id: str, kind: str, detail: str, now: datetime) -> None:
        """A progress line the user can see. Never model text or event contents."""
        self._store._run(
            "INSERT INTO task_events VALUES (?, ?, ?, ?, ?)",
            uuid.uuid4().hex,
            task_id,
            _ts(now),
            kind,
            detail[:200],
        )

    def events(self, task_id: str) -> list[dict[str, str]]:
        rows = self._store._all(
            "SELECT at, kind, detail FROM task_events WHERE task_id = ? ORDER BY at, id",
            task_id,
        )
        return [{"at": str(r[0]), "kind": str(r[1]), "detail": str(r[2])} for r in rows]

    # Reconciliation helpers ---------------------------------------------------------------

    def proposals_since(self, user_id: str, conversation_id: str, since: datetime) -> list[str]:
        """Ids of proposals made in this conversation at or after ``since``, newest first."""
        rows = self._store._all(
            "SELECT id, created_at FROM proposals WHERE user_id = ? AND conversation_id = ?",
            user_id,
            conversation_id,
        )
        made = [(datetime.fromisoformat(str(r[1])), str(r[0])) for r in rows]
        return [pid for at, pid in sorted(made, reverse=True) if at >= since]

    @contextmanager
    def _tx(self) -> Iterator[Any]:
        with self._store._transaction() as db:
            yield db


class _Lease:
    """The worker's hold on one task: renewed before each action, checked for cancellation."""

    def __init__(
        self,
        tasks: TaskStore,
        task: Task,
        owner: str,
        lease: timedelta,
        clock: Callable[[], datetime],
    ) -> None:
        self.tasks, self.task, self.owner, self.lease, self.clock = (
            tasks,
            task,
            owner,
            lease,
            clock,
        )

    def check(self) -> None:
        if not self.tasks.renew(self.task.id, self.owner, self.clock(), self.lease):
            raise LeaseLost(self.task.id)
        if self.tasks.cancel_requested(self.task.id):
            raise TaskCancelled(self.task.id)

    def event(self, kind: str, detail: str) -> None:
        self.tasks.event(self.task.id, kind, detail, self.clock())


class _TaskModel:
    """The real model, with a lease check and a progress line around every call."""

    def __init__(self, inner: Model, lease: _Lease) -> None:
        self._inner, self._lease = inner, lease
        self.name = inner.name
        self._calls = 0

    def respond(
        self, system: str, history: Sequence[Message], tools: Sequence[ToolSpec]
    ) -> ModelReply:
        self._lease.check()
        self._calls += 1
        self._lease.event("model_call", f"model call {self._calls}")
        reply = self._inner.respond(system, history, tools)
        if reply.tool_calls:
            names = ", ".join(c.name for c in reply.tool_calls)
            self._lease.event("tool_calls", f"model asked for: {names}"[:200])
        return reply


class _ReadOnlyApi:
    """The API client a background turn gets: reads go through, writes are refused."""

    def __init__(self, inner: BaskdApi, lease: _Lease) -> None:
        self._inner, self._lease = inner, lease

    def list_events(self, start: datetime, end: datetime, limit: int) -> list[dict[str, Any]]:
        self._lease.check()
        items = self._inner.list_events(start, end, limit)
        self._lease.event("read", f"read the calendar: {len(items)} events")
        return items

    def get_event(self, event_id: str) -> dict[str, Any]:
        self._lease.check()
        self._lease.event("read", "read one calendar event")
        return self._inner.get_event(event_id)

    def meeting_prep(self, payload: dict[str, Any]) -> dict[str, Any]:
        raise ApiError(403, "not_allowed", "Background turns cannot write", reached=False)


AgentFactory = Callable[[Model, BaskdApi], Agent]
#: ``(account_id, credential_id, kind, scope) -> bool``: does that credential still stand?
CredentialCheck = Callable[[str, str, str, str], bool]
Outcome = tuple[str, dict[str, Any]]


class TaskWorker:
    """Claims tasks from the database and runs them, one at a time.

    ``run_once`` does one unit of work and is what tests drive. ``start`` runs it in a daemon
    thread that polls every ``poll_seconds`` when idle. ``owner`` identifies this worker's
    leases; a fresh one per process means a restarted process never mistakes a dead
    worker's lease for its own.
    """

    def __init__(
        self,
        store: Store,
        tasks: TaskStore,
        api: BaskdApi,
        model: Model | None,
        make_agent: AgentFactory,
        ttl: timedelta,
        *,
        lease: timedelta = timedelta(seconds=120),
        max_attempts: int = 2,
        poll_seconds: float = 2.0,
        agent_disabled: bool = False,
        writes_disabled: bool = False,
        owner: str | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        credential_valid: CredentialCheck | None = None,
    ) -> None:
        self._store, self._tasks, self._api, self._model = store, tasks, api, model
        self._make_agent, self._ttl, self._lease = make_agent, ttl, lease
        self._max_attempts, self._poll = max_attempts, poll_seconds
        self._agent_disabled, self._writes_disabled = agent_disabled, writes_disabled
        self.owner = owner or f"worker-{uuid.uuid4().hex[:12]}"
        self._clock = clock
        self._credential_valid = credential_valid
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    # Running -----------------------------------------------------------------------------

    def start(self) -> None:
        self._thread = threading.Thread(target=self._loop, name="prepd-tasks", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout)

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                worked = self.run_once()
            except Exception as error:  # keep polling; the lease makes the task recoverable
                log.error("background worker error: %s", type(error).__name__)
                worked = None
            if worked is None:
                self._stop.wait(self._poll)

    def run_once(self) -> str | None:
        """Claim and run one task. Returns its id, or None when nothing was claimable."""
        now = self._clock()
        for task_id in self._tasks.claimable(now):
            task = self._tasks.claim(task_id, self.owner, now, self._lease)
            if task is not None:
                self._execute(task)
                return task.id
        return None

    def _execute(self, task: Task) -> None:
        lease = _Lease(self._tasks, task, self.owner, self._lease, self._clock)
        if task.attempts > 1:
            lease.event("resumed", f"attempt {task.attempts}: the previous worker stopped mid-run")
        else:
            lease.event("started", "a worker picked it up")
        try:
            if task.kind == "turn":
                status, result = self._turn(task, lease)
            else:
                status, result = self._approval(task, lease)
        except LeaseLost:
            return  # someone else owns it now and will write the result
        except TaskCancelled:
            status, result = self._cancelled(task)
        except TokenBudgetExceeded as error:
            status, result = (
                "failed",
                {
                    "code": "token_budget_exceeded",
                    "message": f"You have used today's model allowance ({error.used} of "
                    f"{error.limit} tokens). It resets at 00:00 UTC. Nothing was changed.",
                },
            )
        except ModelUnavailable:
            status, result = (
                "failed",
                {
                    "code": "model_unavailable",
                    "message": "The language model is unavailable. Nothing was changed; ask again "
                    "in a minute.",
                },
            )
        except Exception as error:  # never leave a task running forever
            status, result = (
                "failed",
                {
                    "code": "agent_error",
                    "message": f"The run stopped on an unexpected {type(error).__name__}. "
                    "Nothing was changed.",
                },
            )
        if self._tasks.finish(task.id, self.owner, status, result, self._clock()):
            lease.event(status, str(result.get("message", ""))[:200])

    # Acting for the owner ------------------------------------------------------------------

    def _api_for(self, task: Task) -> BaskdApi:
        """The API client acting as the task's owner, through the credential that submitted it.

        Without a recorded credential the client carries no user; an API in ``user`` mode then
        refuses the call (``401``) rather than act for anyone else.
        """
        bind = getattr(self._api, "for_user", None)
        if bind is None or not task.credential_id or not task.credential_kind:
            return self._api
        acting = ActingUser(task.user_id, task.credential_id, task.credential_kind)
        api: BaskdApi = bind(acting)
        return api

    def _credential_ok(self, task: Task) -> bool:
        if self._credential_valid is None:
            return True
        if not task.credential_id or not task.credential_kind:
            return False
        return self._credential_valid(
            task.user_id, task.credential_id, task.credential_kind, task.scope
        )

    @staticmethod
    def _revoked(task: Task) -> Outcome:
        return "failed", {
            "code": "credential_revoked",
            "message": "The sign-in or access token that started this task has been revoked, "
            "has expired, or no longer allows it. Nothing was changed; sign in and ask again.",
            "proposal_id": task.request.get("proposal_id"),
        }

    # Turns -------------------------------------------------------------------------------

    def _turn(self, task: Task, lease: _Lease) -> Outcome:
        cid, text = task.conversation_id, str(task.request["text"])
        if task.cancel_requested:
            raise TaskCancelled(task.id)
        if task.attempts > 1:
            recovered = self._recover_turn(task, text)
            if recovered is not None:
                return recovered
            if task.attempts > self._max_attempts:
                return "failed", {
                    "code": "interrupted",
                    "message": f"The run was interrupted {task.attempts - 1} times before it "
                    "stored anything, so it was stopped. Nothing was changed; ask again.",
                }
        if self._store.is_cancelled(cid):
            return "cancelled", {"message": CANCELLED_MESSAGE}
        if not self._credential_ok(task):
            return self._revoked(task)
        if self._agent_disabled or self._model is None:
            return "failed", {
                "code": "agent_disabled" if self._agent_disabled else "model_unavailable",
                "message": "The agent is not available right now. Nothing was changed; ask "
                "again later.",
            }
        self._tasks.set_base_history(task.id, self.owner, len(self._store.history(cid)))
        agent = self._make_agent(
            _TaskModel(self._model, lease), _ReadOnlyApi(self._api_for(task), lease)
        )
        turn = agent.handle(task.user_id, cid, text)
        if self._tasks.cancel_requested(task.id):
            raise TaskCancelled(task.id)
        result: dict[str, Any] = {
            "message": turn.message,
            "proposal_id": turn.proposal.id if turn.proposal else None,
            "tool_calls": [t.__dict__ for t in turn.tool_calls],
        }
        if turn.status == "answered":
            return "done", result
        if turn.status in ("needs_input", "needs_approval"):
            return turn.status, result
        if self._store.is_cancelled(cid):
            return "cancelled", result
        return "failed", result | {"code": "stopped"}

    def _recover_turn(self, task: Task, text: str) -> Outcome | None:
        """What the interrupted attempt already stored, as this task's result; else None."""
        cid = task.conversation_id
        assert task.first_started_at is not None
        history = self._store.history(cid)
        stored = task.base_history is not None and len(history) > task.base_history
        made = self._tasks.proposals_since(task.user_id, cid, task.first_started_at)
        if made:
            proposal = self._store.proposal(task.user_id, made[0])
            assert proposal is not None
            if not stored:
                # The turn's messages were lost with the worker; keep the conversation
                # readable for the model without inventing what it said.
                note = (
                    f"{text}\n[app] This request ran in the background. The worker restarted "
                    f"after proposing {proposal.id}, which is {proposal.status}."
                )
                self._store.append(cid, [{"role": "user", "text": note}])
            status = "needs_approval" if proposal.status == "pending" else "done"
            return status, {
                "message": f"{proposal.summary}. Recovered after a restart; the model was not "
                "asked again.",
                "proposal_id": proposal.id,
                "recovered": True,
            }
        if stored:
            assert task.base_history is not None
            replies = [
                m.get("text", "")
                for m in history[task.base_history :]
                if m.get("role") == "assistant"
            ]
            message = next((str(t).strip() for t in reversed(replies) if t), "")
            return "done", {
                "message": message or "The turn finished before a restart; see the conversation.",
                "recovered": True,
            }
        return None

    # Approvals ---------------------------------------------------------------------------

    def _approval(self, task: Task, lease: _Lease) -> Outcome:
        pid = str(task.request["proposal_id"])
        proposal = self._store.proposal(task.user_id, pid)
        if proposal is None:
            return "failed", {"code": "not_found", "message": "No such proposal"}
        if task.attempts > 1 and proposal.status == "executing":
            return self._uncertain(task, proposal, lease)
        if task.attempts > 1 and proposal.status in ("executed", "failed"):
            # The previous attempt finished the write but not the task.
            return _approval_result(proposal, recovered=True)
        if task.cancel_requested:
            raise TaskCancelled(task.id)
        if not self._credential_ok(task):
            return self._revoked(task)
        if self._writes_disabled:
            return "failed", {
                "code": "writes_disabled",
                "message": "Changes are paused by an operator. The proposal is still pending.",
            }
        lease.check()
        lease.event("executing", "running the approved changes")
        try:
            done = approve(
                self._store,
                self._api_for(task),
                task.user_id,
                pid,
                str(task.request["payload_hash"]),
                self._ttl,
                now=self._clock(),
            )
        except ApprovalError as error:
            return "failed", {"code": error.code, "message": error.message, "proposal_id": pid}
        status, result = _approval_result(done)
        if self._tasks.cancel_requested(task.id):
            result["message"] += (
                " The cancel arrived after the changes had started; they were not undone."
            )
        return status, result

    def _uncertain(self, task: Task, proposal: Proposal, lease: _Lease) -> Outcome:
        """The worker died during the write. Report what the calendar shows; do not resend."""
        lease.event("reconcile", "checking the calendar instead of sending the changes again")
        try:
            if not self._credential_ok(task):
                raise ApiError(401, "credential_revoked", "credential revoked", reached=False)
            event = find_existing_event(self._api_for(task), proposal.payload)
        except ApiError:
            found = "The calendar could not be checked either."
            event_id = None
        else:
            event_id = str(event["id"]) if event else None
            found = (
                f"The calendar has the event ({event_id}); the agenda and prep issue may or "
                "may not exist."
                if event_id
                else "No event with this title and time is on the calendar."
            )
        message = (
            "The worker stopped while the approved changes were being made, so the result is "
            f"unknown. {found} Nothing was sent again. Check your calendar, agenda and issues "
            "before asking again; approval refuses a second event with the same title and time."
        )
        outcome = {
            "ok": False,
            "steps": [],
            "uncertain": True,
            "error": {
                "code": "interrupted",
                "message": message,
                "failed_step": None,
                "retryable": False,
            },
            "links": {"event_id": event_id} if event_id else {},
        }
        self._store.finish(task.user_id, proposal.id, "failed", outcome)
        self._store.append(
            proposal.conversation_id,
            [{"role": "user", "text": f"[app] Proposal {proposal.id}: {message}"}],
        )
        return "failed", {
            "code": "outcome_uncertain",
            "message": message,
            "proposal_id": proposal.id,
            "outcome": outcome,
        }

    # Cancellation ------------------------------------------------------------------------

    def _cancelled(self, task: Task) -> Outcome:
        if task.kind == "approve":
            return "cancelled", {
                "message": "Cancelled before the approval ran. Nothing was changed; the "
                "proposal is still pending.",
                "proposal_id": task.request.get("proposal_id"),
            }
        withdrawn = []
        if task.first_started_at is not None:
            for pid in self._tasks.proposals_since(
                task.user_id, task.conversation_id, task.first_started_at
            ):
                if self._store.transition(task.user_id, pid, "pending", "cancelled"):
                    withdrawn.append(pid)
        return "cancelled", {
            "message": "Cancelled. Nothing was changed in your calendar, documents or issues."
            + (" The proposal it had made was withdrawn." if withdrawn else ""),
            "cancelled_proposals": withdrawn,
        }


def _approval_result(proposal: Proposal, recovered: bool = False) -> Outcome:
    outcome = proposal.outcome or {}
    if proposal.status == "executed":
        message = "Approved changes made: event, agenda and prep issue."
        status = "done"
    elif outcome.get("uncertain"):
        message = "Approved, but the result is unknown: check your calendar before trying again."
        status = "failed"
    else:
        failed = (outcome.get("error") or {}).get("failed_step")
        message = f"Approved, but step {failed} failed; completed steps were kept."
        status = "failed"
    if recovered:
        message += " (Recovered after a restart; nothing was sent twice.)"
    return status, {"message": message, "proposal_id": proposal.id, "outcome": outcome}


def _ts(moment: datetime) -> str:
    """Fixed-width UTC timestamps, so string comparison in SQL is time comparison."""
    return moment.astimezone(UTC).isoformat(timespec="microseconds")


def _task(row: tuple[Any, ...]) -> Task:
    return Task(
        id=str(row[0]),
        user_id=str(row[1]),
        conversation_id=str(row[2]),
        kind=str(row[3]),
        request=json.loads(row[4]),
        status=str(row[5]),
        cancel_requested=bool(row[6]),
        attempts=int(row[7]),
        lease_owner=row[8],
        lease_expires_at=datetime.fromisoformat(row[9]) if row[9] else None,
        first_started_at=datetime.fromisoformat(row[10]) if row[10] else None,
        base_history=None if row[11] is None else int(row[11]),
        result=json.loads(row[12]) if row[12] else None,
        seen=bool(row[13]),
        created_at=datetime.fromisoformat(row[14]),
        updated_at=datetime.fromisoformat(row[15]),
        credential_id=row[16],
        credential_kind=row[17],
    )
