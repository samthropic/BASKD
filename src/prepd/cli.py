"""``prepd`` command line: argument parsing and the four commands.

Configuration comes from the environment, and flags override it:

* ``PREPD_API_URL`` (``--api-url``): the API service, default ``http://localhost:8000``.
* ``PREPD_AGENT_URL`` (``--agent-url``): the agent service, default ``http://localhost:8100``.
* ``PREPD_KEY`` (``--key``): your access key for the agent service.
* ``PREPD_API_TOKEN`` (``--api-token``): an optional bearer token for the API service, such as
  a Google identity token when the API is private on Cloud Run.

Exit codes: 0 done, 1 the service reported an error (or nothing to approve, or a background
task that failed or was cancelled), 2 usage error, 3 a service could not be reached.
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from importlib import metadata
from typing import TextIO
from urllib.parse import quote

from prepd import render
from prepd.transport import ConnectionFailed, JsonObject, Transport, UrllibTransport

DEFAULT_API_URL = "http://localhost:8000"
DEFAULT_AGENT_URL = "http://localhost:8100"

EXIT_OK, EXIT_SERVICE_ERROR, EXIT_USAGE, EXIT_UNREACHABLE = 0, 1, 2, 3


class UsageError(Exception):
    """A problem with how the command was called, reported with exit code 2."""


def build_parser() -> argparse.ArgumentParser:
    """The parser for every ``prepd`` command."""
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--api-url", help="API service URL (env PREPD_API_URL)")
    common.add_argument("--agent-url", help="agent service URL (env PREPD_AGENT_URL)")
    common.add_argument("--key", help="agent service access key (env PREPD_KEY)")
    common.add_argument("--api-token", help="bearer token for the API (env PREPD_API_TOKEN)")

    parser = argparse.ArgumentParser(
        prog="prepd", description="Prepare meetings across calendar, storage and issues."
    )
    parser.add_argument("--version", action="version", version=f"prepd {_version()}")
    commands = parser.add_subparsers(dest="command", required=True)

    prep = commands.add_parser(
        "prep",
        parents=[common],
        help="run the fixed meeting-prep workflow (event, agenda, prep issue)",
    )
    prep.add_argument("--title", required=True)
    prep.add_argument("--start", required=True, help="ISO 8601 with a time zone")
    prep.add_argument("--end", required=True, help="ISO 8601 with a time zone")
    agenda = prep.add_mutually_exclusive_group()
    agenda.add_argument("--agenda", help="agenda text (Markdown)")
    agenda.add_argument("--agenda-file", help="read the agenda from this file")
    prep.add_argument("--event-id", help="resume a run whose event already exists")

    ask = commands.add_parser("ask", parents=[common], help="ask the agent in plain language")
    ask.add_argument("text")
    ask.add_argument("--conversation", help="continue this conversation")
    ask.add_argument(
        "--background",
        action="store_true",
        help="hand it off and return at once; check later with prepd status <task id>",
    )

    approve = commands.add_parser("approve", parents=[common], help="approve a proposal")
    approve.add_argument("proposal_id")
    approve.add_argument("--yes", action="store_true", help="do not ask for confirmation")
    approve.add_argument(
        "--background", action="store_true", help="run the approved changes as a background task"
    )

    reject = commands.add_parser("reject", parents=[common], help="reject a proposal")
    reject.add_argument("proposal_id")

    cancel = commands.add_parser(
        "cancel", parents=[common], help="stop a conversation (or, with --task, a background task)"
    )
    cancel.add_argument("conversation_id", metavar="id")
    cancel.add_argument("--task", action="store_true", help="the id is a background task's")

    commands.add_parser("tasks", parents=[common], help="list your background tasks")

    task_status = commands.add_parser(
        "status", parents=[common], help="show a background task's status and progress"
    )
    task_status.add_argument("task_id")
    task_status.add_argument(
        "--wait", action="store_true", help="wait here until it needs you or finishes"
    )
    task_status.add_argument(
        "--interval", type=float, default=3.0, help="seconds between checks with --wait"
    )
    task_status.add_argument(
        "--timeout", type=float, default=900.0, help="give up waiting after this many seconds"
    )
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    transport: Transport | None = None,
    env: Mapping[str, str] | None = None,
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    """Run one command and return its exit code (the console script exits with it)."""
    args = build_parser().parse_args(argv)
    cli = _Cli(
        args,
        transport or UrllibTransport(),
        os.environ if env is None else env,
        stdin or sys.stdin,
        stdout or sys.stdout,
        sleep,
    )
    err = stderr or sys.stderr
    try:
        return cli.run()
    except UsageError as error:
        print(f"prepd: {error}", file=err)
        return EXIT_USAGE
    except ConnectionFailed as error:
        print(f"prepd: {error}", file=err)
        return EXIT_UNREACHABLE


class _Cli:
    def __init__(
        self,
        args: argparse.Namespace,
        transport: Transport,
        env: Mapping[str, str],
        stdin: TextIO,
        stdout: TextIO,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.args = args
        self.transport = transport
        self.env = env
        self.stdin = stdin
        self.stdout = stdout
        self.sleep = sleep

    def run(self) -> int:
        command = self.args.command
        if command == "prep":
            return self.prep()
        if command == "ask":
            return self.ask()
        if command == "approve":
            return self.approve()
        if command == "cancel":
            return self.cancel_task() if self.args.task else self.cancel()
        if command == "tasks":
            return self.tasks()
        if command == "status":
            return self.status()
        return self.reject()

    # --- configuration ----------------------------------------------------------------

    def _setting(self, flag: str | None, name: str, default: str | None = None) -> str | None:
        return flag or self.env.get(name) or default

    @property
    def api_url(self) -> str:
        url = self._setting(self.args.api_url, "PREPD_API_URL", DEFAULT_API_URL)
        return str(url).rstrip("/")

    @property
    def agent_url(self) -> str:
        url = self._setting(self.args.agent_url, "PREPD_AGENT_URL", DEFAULT_AGENT_URL)
        return str(url).rstrip("/")

    def _agent_headers(self) -> dict[str, str]:
        key = self._setting(self.args.key, "PREPD_KEY")
        if not key:
            raise UsageError(
                "no access key for the agent service. Ask the team for one, then run "
                "`export PREPD_KEY=<your key>` (or pass --key)."
            )
        return {"Authorization": f"Bearer {key}"}

    def _out(self, lines: Sequence[str]) -> None:
        for line in lines:
            print(line, file=self.stdout)

    # --- commands ---------------------------------------------------------------------

    def prep(self) -> int:
        args = self.args
        agenda = args.agenda or ""
        if args.agenda_file:
            try:
                with open(args.agenda_file, encoding="utf-8") as handle:
                    agenda = handle.read()
            except OSError as error:
                raise UsageError(f"cannot read --agenda-file: {error.strerror}") from error
        body: JsonObject = {
            "title": args.title,
            "start": args.start,
            "end": args.end,
            "agenda": agenda,
        }
        if args.event_id:
            body["event_id"] = args.event_id
        headers = {}
        token = self._setting(args.api_token, "PREPD_API_TOKEN")
        if token:
            headers["Authorization"] = f"Bearer {token}"

        self._out(["Preparing the meeting: calendar event, agenda document, prep issue…"])
        status, answer = self.transport.send(
            "POST", f"{self.api_url}/workflows/meeting-prep", headers, body
        )
        if status == 201:
            self._out(render.prep_success(answer))
            return EXIT_OK
        command = render.PrepCommand(
            title=args.title,
            start=args.start,
            end=args.end,
            agenda=args.agenda,
            agenda_file=args.agenda_file,
        )
        self._out(render.prep_error(status, answer, command))
        return EXIT_SERVICE_ERROR

    def ask(self) -> int:
        headers = self._agent_headers()
        conversation = self.args.conversation
        if self.args.background:
            body: JsonObject = {"text": self.args.text}
            if conversation:
                body["conversation_id"] = conversation
            return self._hand_off(headers, body)
        if not conversation:
            status, answer = self.transport.send(
                "POST", f"{self.agent_url}/v1/conversations", headers, {}
            )
            if status != 201:
                self._out(render.agent_error(status, answer))
                return EXIT_SERVICE_ERROR
            conversation = str(answer.get("id"))
            self._out([f"conversation: {conversation}"])
        status, answer = self.transport.send(
            "POST",
            f"{self.agent_url}/v1/conversations/{quote(conversation, safe='')}/messages",
            headers,
            {"text": self.args.text},
        )
        if status != 200:
            self._out(render.agent_error(status, answer))
            return EXIT_SERVICE_ERROR
        self._out(render.reply(answer))
        return EXIT_OK

    def approve(self) -> int:
        headers = self._agent_headers()
        url = f"{self.agent_url}/v1/proposals/{quote(self.args.proposal_id, safe='')}"
        status, proposal = self.transport.send("GET", url, headers, None)
        if status != 200:
            self._out(render.agent_error(status, proposal))
            return EXIT_SERVICE_ERROR
        self._out(render.proposal_lines(proposal))
        if proposal.get("status") != "pending":
            self._out([f"This proposal is {proposal.get('status')}; there is nothing to approve."])
            return EXIT_SERVICE_ERROR
        changes = len(proposal.get("changes") or [])
        if not self.args.yes:
            print(f"Apply these {changes} changes? [y/N] ", end="", file=self.stdout, flush=True)
            if self.stdin.readline().strip().lower() not in ("y", "yes"):
                self._out(["Not approved. Nothing was changed."])
                return EXIT_OK
        if self.args.background:
            approval = {
                "proposal_id": proposal.get("id"),
                "payload_hash": proposal.get("payload_hash"),
            }
            return self._hand_off(headers, {"approve": approval})
        status, answer = self.transport.send(
            "POST", f"{url}/approve", headers, {"payload_hash": proposal.get("payload_hash")}
        )
        if status != 200:
            self._out(render.agent_error(status, answer))
            return EXIT_SERVICE_ERROR
        self._out(render.outcome_lines(answer))
        outcome = answer.get("outcome")
        ok = isinstance(outcome, dict) and bool(outcome.get("ok"))
        return EXIT_OK if ok else EXIT_SERVICE_ERROR

    def reject(self) -> int:
        headers = self._agent_headers()
        url = f"{self.agent_url}/v1/proposals/{quote(self.args.proposal_id, safe='')}/reject"
        status, answer = self.transport.send("POST", url, headers, {})
        if status != 200:
            self._out(render.agent_error(status, answer))
            return EXIT_SERVICE_ERROR
        self._out(["Rejected. Nothing was changed."])
        return EXIT_OK

    def cancel(self) -> int:
        headers = self._agent_headers()
        cid = quote(self.args.conversation_id, safe="")
        url = f"{self.agent_url}/v1/conversations/{cid}/cancel"
        status, answer = self.transport.send("POST", url, headers, {})
        if status != 200:
            self._out(render.agent_error(status, answer))
            return EXIT_SERVICE_ERROR
        lines = [str(answer.get("message", "Cancelled."))]
        for pid in answer.get("cancelled_proposals") or []:
            lines.append(f"  proposal {pid} cancelled; it can no longer be approved")
        self._out(lines)
        return EXIT_OK

    # --- background tasks ------------------------------------------------------------

    def _hand_off(self, headers: dict[str, str], body: JsonObject) -> int:
        status, answer = self.transport.send("POST", f"{self.agent_url}/v1/tasks", headers, body)
        if status != 202:
            self._out(render.agent_error(status, answer))
            return EXIT_SERVICE_ERROR
        self._out(render.handed_off(answer))
        return EXIT_OK

    def tasks(self) -> int:
        headers = self._agent_headers()
        status, answer = self.transport.send("GET", f"{self.agent_url}/v1/tasks", headers, None)
        if status != 200:
            self._out(render.agent_error(status, answer))
            return EXIT_SERVICE_ERROR
        self._out(render.task_list(answer.get("tasks") or []))
        return EXIT_OK

    def status(self) -> int:
        headers = self._agent_headers()
        url = f"{self.agent_url}/v1/tasks/{quote(self.args.task_id, safe='')}"
        waited = 0.0
        while True:
            status, task = self.transport.send("GET", url, headers, None)
            if status != 200:
                self._out(render.agent_error(status, task))
                return EXIT_SERVICE_ERROR
            active = task.get("status") in ("queued", "running")
            if not (self.args.wait and active) or waited >= self.args.timeout:
                break
            self.sleep(self.args.interval)
            waited += self.args.interval
        self._out(render.task_lines(task))
        if active and self.args.wait:
            self._out([f"Still {task.get('status')} after {waited:.0f} s; it keeps running."])
        return EXIT_SERVICE_ERROR if task.get("status") in ("failed", "cancelled") else EXIT_OK

    def cancel_task(self) -> int:
        headers = self._agent_headers()
        tid = quote(self.args.conversation_id, safe="")
        url = f"{self.agent_url}/v1/tasks/{tid}/cancel"
        status, answer = self.transport.send("POST", url, headers, {})
        if status != 200:
            self._out(render.agent_error(status, answer))
            return EXIT_SERVICE_ERROR
        self._out(render.task_lines(answer))
        return EXIT_OK


def _version() -> str:
    try:
        return metadata.version("baskd")
    except metadata.PackageNotFoundError:  # pragma: no cover - only outside an install
        return "unknown"
