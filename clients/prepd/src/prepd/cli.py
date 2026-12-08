"""``prepd`` command line: argument parsing and the commands.

Account commands: ``login`` (Google sign-in in your browser), ``logout``, ``whoami``,
``sessions``, ``connect`` / ``connections`` / ``disconnect`` (your own Google Calendar,
Dropbox and Trello), and ``token`` (personal access tokens for scripts). Work commands:
``ask``, ``approve``, ``reject``, ``cancel``, ``prep`` (the fixed workflow, sent straight
to an API service that runs in shared-account mode), and for background runs ``ask
--background``, ``approve --background``, ``tasks``, ``status`` and ``cancel --task``.

Configuration comes from the environment, and flags override it:

* ``PREPD_API_URL`` (``--api-url``): the API service, default ``http://localhost:8000``
  (only ``prep`` calls it, and only a local or shared-account API accepts that).
* ``PREPD_AGENT_URL`` (``--agent-url``): the agent service, default the deployed one
  (:data:`DEFAULT_AGENT_URL`), so an installed copy works without configuration. For a local
  stack set it to ``http://localhost:8100``.
* ``PREPD_KEY`` (``--key``): a personal access token for the agent service. Without it the
  session saved by ``prepd login`` is used.
* ``PREPD_API_TOKEN`` (``--api-token``): an optional bearer token for the API service, such as
  a Google identity token when the API is private on Cloud Run.

Exit codes: 0 done, 1 the service reported an error (or nothing to approve, or a background
task that failed or was cancelled), 2 usage error, 3 a service could not be reached.
"""

from __future__ import annotations

import argparse
import codecs
import getpass
import io
import os
import socket
import sys
import time
import webbrowser
from collections.abc import Callable, Mapping, Sequence
from typing import TextIO
from urllib.parse import quote

from prepd import __version__, render
from prepd.auth import (
    AuthorizationFailed,
    Authorizer,
    CredentialStore,
    LoopbackAuthorizer,
    default_credentials,
    pkce_pair,
)
from prepd.transport import ConnectionFailed, JsonObject, Transport, UrllibTransport

DEFAULT_API_URL = "http://localhost:8000"
#: The deployed agent service (Cloud Run, prod). Sessions are stored per agent URL.
DEFAULT_AGENT_URL = "https://baskd-agent-2h3zmmmvma-ue.a.run.app"
PROVIDERS = ("google", "dropbox", "trello")

EXIT_OK, EXIT_SERVICE_ERROR, EXIT_USAGE, EXIT_UNREACHABLE = 0, 1, 2, 3
EXIT_INTERRUPTED = 130  # the shell convention for a command stopped with Ctrl+C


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
    parser.add_argument("--version", action="version", version=f"prepd {__version__}")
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
    commands.add_parser("login", parents=[common], help="sign in with Google in your browser")
    logout = commands.add_parser("logout", parents=[common], help="end this session")
    logout.add_argument("--all", action="store_true", help="end every session of your account")
    commands.add_parser("whoami", parents=[common], help="show the account you are signed in as")
    commands.add_parser("sessions", parents=[common], help="list your active sessions")
    commands.add_parser(
        "connections", parents=[common], help="show your calendar, storage and issue connections"
    )
    connect = commands.add_parser("connect", parents=[common], help="connect one of your accounts")
    connect.add_argument("provider", choices=PROVIDERS)
    connect.add_argument("--list-id", help="Trello: the list prep issues go to")
    disconnect = commands.add_parser(
        "disconnect", parents=[common], help="remove a connection and revoke its access"
    )
    disconnect.add_argument("provider", choices=PROVIDERS)

    token = commands.add_parser("token", help="personal access tokens for scripts")
    actions = token.add_subparsers(dest="action", required=True)
    create = actions.add_parser("create", parents=[common], help="make a token (shown once)")
    create.add_argument("--name", required=True)
    create.add_argument("--days", type=int, default=30, help="lifetime in days (default 30)")
    create.add_argument(
        "--scope",
        action="append",
        choices=("chat", "approve"),
        help="what the token may do; repeat for both (default: chat)",
    )
    actions.add_parser("list", parents=[common], help="list your tokens")
    revoke = actions.add_parser("revoke", parents=[common], help="revoke a token")
    revoke.add_argument("token_id")
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    transport: Transport | None = None,
    env: Mapping[str, str] | None = None,
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
    credentials: CredentialStore | None = None,
    authorize: Authorizer | None = None,
    open_browser: Callable[[str], object] | None = None,
    read_secret: Callable[[str], str] | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    """Run one command and return its exit code (the console script exits with it)."""
    args = build_parser().parse_args(argv)
    environment = os.environ if env is None else env
    out = stdout or _tolerant(sys.stdout)
    source = stdin or sys.stdin
    cli = _Cli(
        args,
        transport or UrllibTransport(),
        environment,
        source,
        out,
        credentials if credentials is not None else default_credentials(environment),
        authorize or LoopbackAuthorizer(announce=lambda line: print(line, file=out)),
        open_browser or webbrowser.open,
        read_secret or (lambda prompt: _read_secret(prompt, source, out)),
        sleep,
    )
    err = stderr or _tolerant(sys.stderr)
    try:
        return cli.run()
    except UsageError as error:
        print(f"prepd: {error}", file=err)
        return EXIT_USAGE
    except AuthorizationFailed as error:
        print(f"prepd: {error}", file=err)
        return EXIT_SERVICE_ERROR
    except ConnectionFailed as error:
        print(f"prepd: {error}", file=err)
        return EXIT_UNREACHABLE
    except KeyboardInterrupt:
        # Ctrl+C is a normal way to stop waiting: no traceback (Team 4's launch feedback, #116).
        print("\nprepd: stopped.", file=err)
        return EXIT_INTERRUPTED


class _Cli:
    def __init__(
        self,
        args: argparse.Namespace,
        transport: Transport,
        env: Mapping[str, str],
        stdin: TextIO,
        stdout: TextIO,
        credentials: CredentialStore,
        authorize: Authorizer,
        open_browser: Callable[[str], object],
        read_secret: Callable[[str], str],
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.args = args
        self.transport = transport
        self.env = env
        self.stdin = stdin
        self.stdout = stdout
        self.credentials = credentials
        self.authorize = authorize
        self.open_browser = open_browser
        self.read_secret = read_secret
        self.sleep = sleep

    def run(self) -> int:
        command = self.args.command
        if command == "token":
            command = f"token_{self.args.action}"
        elif command == "cancel" and self.args.task:
            command = "cancel_task"
        handler: Callable[[], int] = getattr(self, command)
        return handler()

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
        key = self._setting(self.args.key, "PREPD_KEY") or self.credentials.load(self.agent_url)
        if not key:
            raise UsageError(
                "you are not signed in. Run `prepd login` (or, for a script, set PREPD_KEY to "
                "an access token made with `prepd token create`)."
            )
        return {"Authorization": f"Bearer {key}"}

    def _session_headers(self) -> dict[str, str]:
        """Headers for account management, which only a signed-in session may do."""
        token = self.credentials.load(self.agent_url)
        if not token:
            raise UsageError("you are not signed in. Run `prepd login`.")
        return {"Authorization": f"Bearer {token}"}

    def _agent(
        self, method: str, path: str, headers: dict[str, str], body: JsonObject | None = None
    ) -> tuple[int, JsonObject]:
        return self.transport.send(method, f"{self.agent_url}{path}", headers, body)

    def _failed(self, status: int, answer: JsonObject) -> int:
        self._out(render.agent_error(status, answer))
        return EXIT_SERVICE_ERROR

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

    # --- account commands -------------------------------------------------------------

    def login(self) -> int:
        verifier, challenge = pkce_pair()
        # The service scales to zero, so the first request after a quiet spell can take a
        # while; say so instead of looking hung (Team 4's launch feedback, #116).
        self._out([f"Contacting {self.agent_url} (can take up to a minute if it was idle)..."])
        status, started = self._agent(
            "POST", "/v1/auth/login/start", {}, {"code_challenge": challenge}
        )
        if status != 200:
            return self._failed(status, started)
        answer = self.authorize(str(started["authorization_url"]), str(started["redirect_uri"]))
        if answer.get("state") != started["state"]:
            # Not the sign-in this command started: do not send its code anywhere.
            self._out(["✗ The browser came back for a different sign-in. Nothing was saved."])
            return EXIT_SERVICE_ERROR
        status, done = self._agent(
            "POST",
            "/v1/auth/login/complete",
            {},
            {
                "state": answer["state"],
                "code": answer["code"],
                "code_verifier": verifier,
                "label": socket.gethostname()[:80] or "prepd",
            },
        )
        if status != 200:
            return self._failed(status, done)
        self.credentials.save(self.agent_url, str(done["token"]))
        who = done.get("email") or done.get("account_id")
        self._out(
            [
                f"✓ Signed in as {who}.",
                f"  The session is kept in {self.credentials.describe()} until "
                f"{done.get('expires_at')}.",
                "NEXT STEP: run `prepd connections` to see what to connect.",
            ]
        )
        return EXIT_OK

    def logout(self) -> int:
        token = self.credentials.load(self.agent_url)
        if not token:
            self._out(["You are not signed in here."])
            return EXIT_OK
        path = "/v1/auth/logout-all" if self.args.all else "/v1/auth/logout"
        # If the service cannot be reached this raises and the token is kept, so the
        # session can still be revoked later. Deleting it locally would not end it.
        status, answer = self._agent("POST", path, {"Authorization": f"Bearer {token}"}, {})
        if status not in (200, 401):
            return self._failed(status, answer)
        self.credentials.clear(self.agent_url)
        if status == 401:
            self._out(["Signed out. The session had already ended on the service."])
        elif self.args.all:
            self._out([f"Signed out everywhere: {answer.get('revoked')} sessions ended."])
        else:
            self._out(["Signed out. This session no longer works, here or anywhere."])
        return EXIT_OK

    def whoami(self) -> int:
        status, answer = self._agent("GET", "/v1/me", self._agent_headers())
        if status != 200:
            return self._failed(status, answer)
        credential = answer.get("credential") or {}
        self._out(
            [
                f"{answer.get('email') or '(no email)'}  account {answer.get('account_id')}",
                f"signed in with a {credential.get('kind')} ({credential.get('id')}), "
                f"valid until {credential.get('expires_at') or 'it is revoked'}",
            ]
        )
        return EXIT_OK

    def sessions(self) -> int:
        status, answer = self._agent("GET", "/v1/auth/sessions", self._agent_headers())
        if status != 200:
            return self._failed(status, answer)
        for item in answer.get("items") or []:
            here = "  (this one)" if item.get("current") else ""
            self._out(
                [
                    f"{item.get('id')}  {item.get('name')}  last used "
                    f"{item.get('last_used_at')}{here}"
                ]
            )
        self._out(["End all of them with `prepd logout --all`."])
        return EXIT_OK

    def connections(self) -> int:
        status, answer = self._agent("GET", "/v1/connections", self._agent_headers())
        if status != 200:
            return self._failed(status, answer)
        self._out(render.connection_lines(answer.get("items") or []))
        return EXIT_OK

    def connect(self) -> int:
        provider = self.args.provider
        headers = self._session_headers()
        status, started = self._agent("POST", f"/v1/connections/{provider}/start", headers, {})
        if status != 200:
            return self._failed(status, started)
        body: JsonObject = {"state": started["state"]}
        if started.get("kind") == "token":
            url = str(started["authorization_url"])
            self._out(
                [
                    f"Opening {render.PROVIDER_LABEL[provider]} in your browser. If it does not "
                    f"open, visit:\n  {url}",
                    "Click Allow, then copy the token it shows.",
                ]
            )
            self.open_browser(url)
            body["token"] = self.read_secret("Paste the token (it is not shown): ").strip()
            if not body["token"]:
                self._out(["No token given. Nothing was changed."])
                return EXIT_SERVICE_ERROR
        else:
            answer = self.authorize(str(started["authorization_url"]), str(started["redirect_uri"]))
            if answer.get("state") != started["state"]:
                self._out(["✗ The browser came back for a different request. Nothing was saved."])
                return EXIT_SERVICE_ERROR
            body["code"] = answer["code"]
        status, connection = self._agent(
            "POST", f"/v1/connections/{provider}/complete", headers, body
        )
        if status != 200:
            return self._failed(status, connection)
        if provider == "trello" and connection.get("status") != "connected":
            list_id = self.args.list_id or self._choose_list(connection.get("choices") or [])
            if list_id is None:
                self._out(["No list chosen. Run `prepd connect trello` again when ready."])
                return EXIT_SERVICE_ERROR
            status, connection = self._agent(
                "PATCH", "/v1/connections/trello", headers, {"list_id": list_id}
            )
            if status != 200:
                return self._failed(status, connection)
        self._out(render.connection_lines([connection]))
        return EXIT_OK

    def _choose_list(self, choices: Sequence[JsonObject]) -> str | None:
        if not choices:
            self._out(["This Trello account has no open lists. Create one, then connect again."])
            return None
        self._out(["Which list should prep issues go to?"])
        for number, choice in enumerate(choices, start=1):
            self._out([f"  {number}. {choice.get('board')} / {choice.get('list')}"])
        print("Number: ", end="", file=self.stdout, flush=True)
        picked = self.stdin.readline().strip()
        if not picked.isdigit() or not 1 <= int(picked) <= len(choices):
            return None
        return str(choices[int(picked) - 1].get("id"))

    def disconnect(self) -> int:
        provider = self.args.provider
        status, answer = self._agent(
            "DELETE", f"/v1/connections/{provider}", self._session_headers()
        )
        if status != 200:
            return self._failed(status, answer)
        label = render.PROVIDER_LABEL[provider]
        if not answer.get("removed"):
            self._out([f"{label} was not connected."])
        elif answer.get("revoked"):
            self._out([f"✓ {label} disconnected. Prepd's access was revoked at {label}."])
        else:
            self._out(
                [
                    f"✓ {label} disconnected: Prepd deleted its copy of the access.",
                    f"NEXT STEP: {label} did not confirm the revocation. Remove Prepd in your "
                    f"{label} account's connected-apps settings as well.",
                ]
            )
        return EXIT_OK

    def token_create(self) -> int:
        if self.args.days < 1:
            raise UsageError("--days must be at least 1")
        body: JsonObject = {
            "name": self.args.name,
            "scopes": sorted(set(self.args.scope or ["chat"])),
            "expires_in_days": self.args.days,
        }
        status, answer = self._agent("POST", "/v1/tokens", self._session_headers(), body)
        if status != 201:
            return self._failed(status, answer)
        self._out(
            [
                f"Token {answer.get('id')} ({', '.join(answer.get('scopes') or [])}), valid "
                f"until {answer.get('expires_at')}.",
                "It is shown once. Store it now:",
                f"  {answer.get('token')}",
                "Use it with `export PREPD_KEY=<token>`.",
            ]
        )
        return EXIT_OK

    def token_list(self) -> int:
        status, answer = self._agent("GET", "/v1/tokens", self._agent_headers())
        if status != 200:
            return self._failed(status, answer)
        items = answer.get("items") or []
        if not items:
            self._out(["No tokens."])
        for item in items:
            state = "revoked" if item.get("revoked") else f"expires {item.get('expires_at')}"
            self._out(
                [
                    f"{item.get('id')}  {item.get('name')}  "
                    f"[{' '.join(item.get('scopes') or [])}]  {state}  "
                    f"last used {item.get('last_used_at') or 'never'}"
                ]
            )
        return EXIT_OK

    def token_revoke(self) -> int:
        token_id = quote(self.args.token_id, safe="")
        status, answer = self._agent("DELETE", f"/v1/tokens/{token_id}", self._session_headers())
        if status != 200:
            return self._failed(status, answer)
        self._out(["✓ Token revoked. It no longer works."])
        return EXIT_OK


def _tolerant(stream: TextIO) -> TextIO:
    """Let ``stream`` print "?" for a character its encoding lacks instead of raising.

    The output uses "✓", "✗" and "…". A Windows code page (cp1252, cp437) or a C locale cannot
    encode all of them, and without this a command would stop with ``UnicodeEncodeError``
    partway through its output, most often when it is piped or redirected.
    """
    if isinstance(stream, io.TextIOWrapper) and codecs.lookup(stream.encoding).name != "utf-8":
        stream.reconfigure(errors="replace")
    return stream


def _read_secret(prompt: str, stdin: TextIO, stdout: TextIO) -> str:
    """Read a pasted secret without echoing it when there is a terminal to hide it on."""
    if stdin is sys.stdin and sys.stdin.isatty():  # pragma: no cover - needs a terminal
        return getpass.getpass(prompt)
    print(prompt, end="", file=stdout, flush=True)
    return stdin.readline()
