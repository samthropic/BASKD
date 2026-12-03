# BASK'D

[![CI](https://github.com/samthropic/BASKD/actions/workflows/ci.yml/badge.svg)](https://github.com/samthropic/BASKD/actions/workflows/ci.yml)

Open Source and Professional Software Development, Fall '26 group project.

A small, complete calendar service: a FastAPI HTTP API in front of a **real calendar
provider (Google Calendar)**, with the provider hidden behind one interface so the same API
also runs against an in-memory fake for fast, deterministic tests.

**Status: final release `v0.1.0` (spec Levels 1–5).** Every operation runs against the real
Google Calendar ([`TUTORIAL.md`](TUTORIAL.md) shows each one, expected vs actual), failures
are reported consistently and logged with request ids, and the provider sits behind one
injected interface. [`CHANGELOG.md`](CHANGELOG.md) lists what changed in each release;
[`docs/REQUIREMENTS.md`](docs/REQUIREMENTS.md) maps the spec levels to evidence.
Earlier releases: `v0.1.0-alpha.1` (Milestone 1, Oct 7) and `v0.1.0-rc.1` (review release, Oct 14).

## Install prepd

`prepd` is the product's command-line client: you ask for a meeting in plain language, it
shows the calendar event, agenda document and prep issue it would create, and nothing is
written until you approve. You do not need this repository, Python or a server. Download one
file from the [latest release](https://github.com/samthropic/BASKD/releases/latest):

| Your computer | File |
| --- | --- |
| macOS, Apple Silicon (M1 or newer) | `prepd-0.5.1-macos-arm64` |
| macOS, Intel | `prepd-0.5.1-macos-x86_64` |
| Windows 10 or 11, 64-bit | `prepd-0.5.1-windows-x86_64.exe` |
| Linux, x86_64, glibc 2.35 or newer (Ubuntu 22.04, Debian 12, Fedora 36 and later) | `prepd-0.5.1-linux-x86_64` |
| Anything else with Python 3.10 or newer (ARM or older Linux, Alpine) | `prepd-0.5.1-py3-none-any.whl`, see "With Python" below |

**macOS and Linux** (Terminal). Use the file name from the table; on Linux the check is
`sha256sum --ignore-missing -c SHA256SUMS`:

```bash
cd ~/Downloads
curl -LO https://github.com/samthropic/BASKD/releases/download/v0.5.1/prepd-0.5.1-macos-arm64
curl -LO https://github.com/samthropic/BASKD/releases/download/v0.5.1/SHA256SUMS
shasum -a 256 --ignore-missing -c SHA256SUMS     # must print "prepd-0.5.1-macos-arm64: OK"
sudo mkdir -p /usr/local/bin
sudo install -m 755 prepd-0.5.1-macos-arm64 /usr/local/bin/prepd
prepd --version                                   # prepd 0.5.1
```

**Windows** (PowerShell):

```powershell
cd $HOME\Downloads
curl.exe -LO https://github.com/samthropic/BASKD/releases/download/v0.5.1/prepd-0.5.1-windows-x86_64.exe
curl.exe -LO https://github.com/samthropic/BASKD/releases/download/v0.5.1/SHA256SUMS
# must print True: the file's SHA-256 is the one the release lists
(Select-String 'windows-x86_64.exe' SHA256SUMS).Line.Split(' ')[0] -eq (Get-FileHash prepd-0.5.1-windows-x86_64.exe).Hash
Move-Item prepd-0.5.1-windows-x86_64.exe "$env:LOCALAPPDATA\Microsoft\WindowsApps\prepd.exe"
prepd --version                                   # prepd 0.5.1
```

`WindowsApps` is a folder of your own that Windows already searches for commands. Any other
folder works too: run the file by its path (`.\prepd.exe`) or add the folder to `Path`.

**Check that the file is ours.** `SHA256SUMS` on the release page lists the SHA-256 of every
file, which the commands above compare with your download. Each file also has a build
provenance attestation, signed through GitHub: it proves the file was built by this
repository's release workflow from the tagged commit, not uploaded by hand. With the
[GitHub CLI](https://cli.github.com/):

```bash
gh attestation verify prepd-0.5.1-macos-arm64 --repo samthropic/BASKD
```

**If the system refuses to start it.** The executables are not signed with an Apple or
Microsoft developer certificate, so a copy downloaded with a browser is held back the first
time. macOS ("Apple could not verify..."): run
`xattr -d com.apple.quarantine /usr/local/bin/prepd`, or allow it under System Settings →
Privacy & Security → Open Anyway. Windows ("Windows protected your PC"): More info → Run
anyway, or `Unblock-File` on the file. Do the check above first; it is what tells you the file
is the released one.

**With Python** (3.10 or newer) instead of an executable, using
[`uv`](https://docs.astral.sh/uv/) or [`pipx`](https://pipx.pypa.io/):

```bash
uv tool install https://github.com/samthropic/BASKD/releases/download/v0.5.1/prepd-0.5.1-py3-none-any.whl
pipx install https://github.com/samthropic/BASKD/releases/download/v0.5.1/prepd-0.5.1-py3-none-any.whl
```

`prepd` is not on PyPI yet; once it is, `uv tool install prepd` or `pipx install prepd` does
the same. To update, install the newer release the same way; to remove it, delete the file
(or `uv tool uninstall prepd`).

**First run.** `prepd` talks to our deployed service, so there is nothing to configure:

```bash
prepd login              # opens your browser: sign in with Google
prepd connect google     # your Google Calendar
prepd connect dropbox    # where agendas are saved
prepd connect trello     # where prep issues go; you pick the list
prepd ask "Set up a 30-minute retro next Friday at 2pm about launch feedback"
prepd approve <proposal id>     # shows the exact changes, asks, then makes them
```

Each `connect` opens the browser once; `prepd connections` shows what is still missing. The
changes land in your own accounts. Google's sign-in for Prepd is still in its testing mode,
so only addresses the team has added can sign in: ask the team to add yours (anyone else sees
"access blocked"). What each command does, how to sign out and how to disconnect a provider
are under [Getting started with your own accounts](#getting-started-with-your-own-accounts-level-41).

## Team

- Sam Fiallos
- Arda Dinc
- Bryant Luna-Ramos
- Karthik Ganeshan
- Daniel Zhang

## Documentation map

| Document | What it answers |
| --- | --- |
| this README | How do I run it, what does the API do, why is it built this way |
| [`TUTORIAL.md`](TUTORIAL.md) | The demo: each operation run against the real calendar by its owner, expected vs actual, with screenshots |
| [`docs/REQUIREMENTS.md`](docs/REQUIREMENTS.md) | What exactly did we commit to for Levels 1-2, under which assumptions, and how do we know it works |
| [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) | Module-by-module tour, the provider interface, how to add a provider |
| [`TESTING.md`](TESTING.md) | What the tests establish, the cases we chose and why, how to run them, known gaps |
| [`docs/DECISIONS.md`](docs/DECISIONS.md) | The engineering decision behind the provider setup: alternatives, evidence, tradeoffs, when to revisit |
| [`docs/COST.md`](docs/COST.md) | The cost of `GET /events`: local work, provider calls, what Google does that we cannot see |
| [`docs/FINAL_RELEASE_CHECKLIST.md`](docs/FINAL_RELEASE_CHECKLIST.md) | What the October 21 final release still needs, with owners and draft release notes |
| [`docs/HUMAN_STEPS.md`](docs/HUMAN_STEPS.md) | Things only a human can do: Google Cloud project, service account key, sharing the test calendar, GitHub secrets, access/permissions |
| [`docs/DEPLOYMENT.md`](docs/DEPLOYMENT.md) | Running it somewhere other than a laptop (Docker, Cloud Run), configuration and rollback |
| [`docs/OPERATIONS.md`](docs/OPERATIONS.md) | Operate the deployed service: five questions, failure runbook, cost, blast radius, signals → actions |
| [`docs/READINESS.md`](docs/READINESS.md) | Prepd launch readiness (HW3 Level 5): launch scope and SLOs, load-test results, capacity, kill switches, rollback, agent runbook, rehearsals and the launch decision |
| [`docs/SLO.md`](docs/SLO.md) | What we promise for `GET /events/{id}` (availability and latency SLOs), the burn-rate alert and the error budget policy |
| [`docs/NEXT_STEPS.md`](docs/NEXT_STEPS.md) | Prioritised backlog after Milestone 1 (Levels 3+, extensions, process) |
| [`docs/TEAM_AGREEMENT.md`](docs/TEAM_AGREEMENT.md) | How we work together (fill in and accept as a team) |
| [`AGENTS.md`](AGENTS.md) | Development workflow, review and release process; the "what to touch for a given change" map; the instructions coding agents follow in this repo |
| [`CONTRIBUTING.md`](CONTRIBUTING.md) | The five-step version of the above for a first contribution |

## For developers: quick start from source

Using the product needs none of this ([Install prepd](#install-prepd)). To work on the code:
**Python 3.12** (pinned in `.python-version`) and [`uv`](https://docs.astral.sh/uv/)
(`brew install uv`, `pipx install uv`, or `curl -LsSf https://astral.sh/uv/install.sh | sh`).
`uv` downloads the right Python if you do not have it.

```bash
git clone https://github.com/samthropic/BASKD.git && cd BASKD
uv sync --locked                 # exact dependency versions from uv.lock, into .venv
uv run pytest                    # fast suite; provider tests auto-skip without credentials
BASKD_PROVIDER=memory uv run uvicorn baskd.app:create_app --factory --reload
```

Open <http://127.0.0.1:8000/docs> for the interactive API, or in a second terminal run
`uv run python scripts/demo.py` to watch the create → get → list → replace → delete slice.

To run against the **real Google Calendar**: follow [`docs/HUMAN_STEPS.md`](docs/HUMAN_STEPS.md)
once per team (Google Cloud project, service account, shared test calendar), then

```bash
cp .env.example .env             # set BASKD_GOOGLE_CALENDAR_ID, put the key in secrets/
uv run pytest -m integration     # the same slice against Google; cleans up after itself
uv run uvicorn baskd.app:create_app --factory --reload
```

`make help` lists shortcuts (`make test`, `make lint`, `make typecheck`, `make check`, `make run`,
`make demo`); every target is a one-line `uv` command you can also run directly.

## Prepd: the meeting-prep agent (HW3 Milestone 2)

Prepd turns "set up sprint planning next Tuesday at 10" into a calendar event, an agenda in
cloud storage and a prep issue, **after you approve the exact changes**. Brief:
[`docs/product/BRIEF.md`](docs/product/BRIEF.md); design: [DESIGN.md](DESIGN.md#hw3-milestone-2-prepd);
launch readiness, load tests and the operator runbook: [`docs/READINESS.md`](docs/READINESS.md).

**Try the deployed product** (no server to run, no repository to clone):
[install `prepd`](#install-prepd), sign in and connect your accounts as shown there, then

```bash
prepd ask "What meetings do I have next week?"
prepd ask "Set up a 30-minute retro next Friday at 2pm about launch feedback"
prepd approve <proposal id>     # shows the exact changes first
```

Or hand a request off and come back to it (background runs, once enabled on the service):

```bash
prepd ask --background "Prepare next Friday's retro"   # prints a task id; you can leave
prepd tasks                    # * marks tasks that need you or finished since you looked
prepd status <task id> --wait  # progress; waits until it needs you or finishes
prepd cancel <task id> --task
```

The deployed service runs in sign-in mode (since v0.5.0): every request acts on the
signed-in person's own Google Calendar, Dropbox and Trello, and there is no shared account
to fall back to. The operator setup behind it is
[`docs/HUMAN_STEPS.md` §9](docs/HUMAN_STEPS.md#9-level-41-sign-in-and-per-user-connections).

### Getting started with your own accounts (Level 4.1)

On a deployment with sign-in switched on (`BASKD_AUTH_MODE=user` on the API service, as on
the deployed one), you need no key from the team: a Google account to sign in with, and your
own Google Calendar, Dropbox and Trello accounts. With `prepd` [installed](#install-prepd):

```bash
prepd login                 # opens your browser: sign in with Google
prepd connections           # shows what is connected and what to run next
prepd connect google        # browser: allow Prepd to see and edit calendar events
prepd connect dropbox       # browser: allow Prepd to read and write its files
prepd connect trello        # browser: click Allow, paste the token, pick a list
prepd ask "Set up a 30-minute retro next Friday at 2pm about launch feedback"
prepd approve <proposal id> # shows the exact changes; they land in YOUR accounts
```

`prepd` uses the deployed agent service unless `PREPD_AGENT_URL` (or `--agent-url`) names
another one, such as a local stack.

Come back later and just run `prepd ask ...`: the session is kept in your operating system's
credential store (Keychain, Credential Locker, Secret Service) for 30 days, or 14 days without
use, and your connections renew themselves.

| When you want to... | Run | What it does |
| --- | --- | --- |
| See who you are signed in as | `prepd whoami` | Account id, email, and which credential is in use |
| Stop using this machine | `prepd logout` | Revokes the session **on the server**, then forgets it locally. Your account and connections stay |
| End a lost laptop's session | `prepd logout --all` (list them: `prepd sessions`) | Revokes every session of your account, everywhere |
| Stop Prepd using a provider | `prepd disconnect dropbox` | Deletes Prepd's stored access and revokes it at the provider. Your Prepd account and the other connections stay. Pending proposals stay pending and fail with `provider_not_connected` until you connect again |
| Fix "needs attention" | `prepd connect <provider>` again | A connection needs attention when the provider revoked or expired Prepd's access (Trello tokens last 30 days). Reconnecting keeps your conversations and pending proposals |
| Let a script act for you | `prepd token create --name ci --scope chat` | A personal access token, shown once. `chat` may talk and read proposals, `approve` may approve them. A token can never manage sessions, tokens or connections. `prepd token list`, `prepd token revoke <id>` |

Things worth knowing: signing in with Google does **not** give Prepd your calendar; that is
the separate `prepd connect google`, and it asks only for calendar events. Prepd never asks
for a provider password. If you have no connection, Prepd says so and stops; it never uses
the team's account or anyone else's. If you lose access to your Google account, recover it
with Google: Prepd has no password of its own to reset. `prepd connect` listens on
`127.0.0.1:8765` for the browser to come back; if that port is busy, close what uses it.
`prepd connect trello` authorizes whichever Trello account your browser is logged in to, and
that account needs at least one open board with a list; otherwise it says "no open lists" (check
the avatar on trello.com, or create a board and connect again). Sessions are stored per agent
URL: if you point `PREPD_AGENT_URL` at another service, `prepd` looks for a session there and
says you are not signed in until you run `prepd login` for it.
`prepd prep` (the fixed workflow, sent straight to the API) only works against an API in
shared-account mode. To remove your data, disconnect each provider and ask the team to delete
the account (an operator step, see [DESIGN.md P9](DESIGN.md#p9-level-41-secure-the-service)).

### Running it yourself

Three pieces: the `prepd` CLI ([`clients/prepd`](clients/prepd/README.md), its own package), the agent service
(`src/baskd/agent`, a separate FastAPI app with its own database: PostgreSQL when deployed, SQLite locally), and the API service
above, which is the only thing that talks to the providers.

```bash
uv sync --locked
# 1. the API service (in-memory calendar, storage and issues)
BASKD_PROVIDER=memory uv run uvicorn baskd.app:create_app --factory --port 8000
# 2. an access key: prints the key for you and the entry for the service
uv run python -m baskd.agent.keys "$USER"
# 3. the agent service (needs a Claude API key for the model)
BASKD_AGENT_KEYS="<entry from step 2>" BASKD_AGENT_ANTHROPIC_API_KEY=sk-ant-... \
  uv run uvicorn baskd.agent.app:create_agent_app --factory --port 8100
# 4. use it: point prepd at the local agent (its default is the deployed one)
export PREPD_AGENT_URL=http://localhost:8100 PREPD_KEY=<key from step 2>
uv run prepd ask "set up sprint planning on Tuesday at 10am, 30 minutes, agenda: goals, risks"
uv run prepd approve <proposal id>        # shows the exact changes, then runs them
uv run prepd prep --title ... --start ... --end ... --agenda ...   # no agent, no model
```

| Agent service route | What it does |
| --- | --- |
| `POST /v1/conversations` | Start a conversation (201 `{"id"}`) |
| `POST /v1/conversations/{id}/messages` `{"text"}` | One turn: `status` is `answered`, `needs_input`, `needs_approval` (with the `proposal`) or `stopped` |
| `GET /v1/proposals/{id}` | A proposal: `status`, `changes`, `payload`, `payload_hash`, `outcome` |
| `POST /v1/proposals/{id}/approve` `{"payload_hash"}` | Run that exact version once; returns the outcome per step |
| `POST /v1/proposals/{id}/reject` | Reject it |
| `POST /v1/conversations/{id}/cancel` | Stop the conversation: pending proposals become `cancelled`, an in-flight turn stops before its next action, and no new turns start. Changes already made stay; cancelling does not undo them (`prepd cancel <conversation id>`) |
| `POST /v1/auth/login/start`, `/complete` | Google sign-in for the terminal client (authorization code + PKCE); `complete` returns the session token once |
| `POST /v1/auth/logout`, `/logout-all`; `GET`/`DELETE /v1/auth/sessions[/{id}]`; `GET /v1/me` | End this session or all of them; list or revoke sessions; who am I |
| `POST`/`GET /v1/tokens`, `DELETE /v1/tokens/{id}` | Personal access tokens: named, scoped (`chat`, `approve`), at most 90 days, shown once |
| `GET /v1/connections`; `POST /v1/connections/{provider}/start`, `/complete`; `PATCH /v1/connections/trello`; `DELETE /v1/connections/{provider}` | The caller's own Google Calendar, Dropbox and Trello connections. Forwarded to the API service, which holds the tokens |
| `POST /v1/tasks` `{"text", "conversation_id"?}` | Hand a turn off: `202` with a task id, at once. A worker runs it; the user can disconnect. Optional `Idempotency-Key` header: a repeat returns the same task (`prepd ask --background`) |
| `POST /v1/tasks` `{"approve": {"proposal_id", "payload_hash"}}` | Run an approval in the background; same hash check as the approve route (`prepd approve --background`) |
| `GET /v1/tasks` | Your recent tasks; `attention: true` marks those that need you or finished since you last read them (`prepd tasks`) |
| `GET /v1/tasks/{id}` | `status` (`queued`, `running`, `needs_input`, `needs_approval`, `done`, `failed`, `cancelled`), `message`, progress `events`, the live `proposal` and its `expires_at` (`prepd status <id> [--wait]`) |
| `POST /v1/tasks/{id}/cancel` | Queued: cancelled, nothing ran. Running turn: stops before its next model call or read, and any proposal it made is withdrawn. Running approval: the changes finish and stay. Waiting for approval: the proposal is withdrawn (`prepd cancel <id> --task`) |

Every route but `/health` and the two sign-in routes needs `Authorization: Bearer
<credential>`: a session from `prepd login`, a personal access token, or an operator key from
`BASKD_AGENT_KEYS`. The service stores only SHA-256 hashes. Managing sessions, tokens and
connections needs a session. Errors use the envelope below with codes `unauthorized` (401),
`insufficient_scope`, `session_required`, `not_invited` (403),
`not_found` (404, also for another user's ids), `proposal_changed`, `proposal_not_pending`,
`conversation_cancelled`, `event_exists`, `provider_not_connected` and
`provider_reconnect_required` (409), `payload_too_large` (413), `proposal_invalid` (422: the
stored proposal no longer passes the checks below; it becomes `invalid` and never runs),
`rate_limited` (429 with `Retry-After`), `token_budget_exceeded` (429: today's model allowance
for the account is used; approvals and `prepd prep` still work), `oauth_state_mismatch` and
`signin_failed` (400), `model_unavailable`, `agent_disabled`, `writes_disabled`,
`calendar_check_failed` and `signin_not_configured` (503). Background runs (`/v1/tasks`,
[DESIGN.md P12](DESIGN.md#p12-run-in-the-background-extra-credit)) take the same credentials
and scopes, act only for the account that submitted them, and add `conversation_busy` and
`idempotency_key_reused` (409), `too_many_tasks` (429) and `background_disabled` (503); a task
that fails says why in `result.code` (`stopped`, `interrupted`, `outcome_uncertain`,
`model_unavailable`, `token_budget_exceeded`, `credential_revoked`, ...).

**What the agent will and will not do** (Level 4.2; design: [DESIGN.md P10](DESIGN.md#p10-containing-the-agent)).
Prepd reads your calendar, proposes meeting prep, and asks when a request is unclear; it
declines other jobs and says what it can do instead. Code, not the model, enforces the rest,
whichever credential you sign in with (session, personal access token or operator key):
nothing is written without your approval of the exact proposal; the agenda never gets
images, HTML or links you did not type yourself (they are removed, and the proposal says so);
other events from your calendar are not copied into the agenda or prep issue, which your team
can see; terminal control characters are stripped from replies; event descriptions are never
sent to the model.

Agent settings (`BASKD_AGENT_*`): `KEYS`, `ANTHROPIC_API_KEY`, `MODEL` (default
`claude-opus-5-5`, with server-side fallbacks on), `EFFORT`, `API_URL`, `API_AUDIENCE` (on Cloud
Run: call the private API with an identity token), `DB_PATH`, `DATABASE_URL` (a
`postgresql://` URL; wins over `DB_PATH`), `MAX_MODEL_CALLS` (6),
`MAX_TOOL_CALLS` (8), `TIMEOUT_SECONDS` (90), `PROPOSAL_TTL_MINUTES` (30),
`DAILY_TOKEN_BUDGET` (300 000 model tokens per account per UTC day), `DISABLE_AGENT`
(stop new model turns), `DISABLE_WRITES` (refuse approvals; nothing is written). Level 4.1:
`ASSERTION_PRIVATE_KEY` (signs the user assertion sent to the API; secret),
`ASSERTION_TTL_SECONDS` (60), `GOOGLE_CLIENT_ID` and `GOOGLE_CLIENT_SECRET` (sign-in),
`OAUTH_REDIRECT_URI` (`http://127.0.0.1:8765/callback`), `SIGNUP_ALLOWLIST` (emails and
`@domains`; empty: anyone Google lets through), `SESSION_DAYS` (30), `SESSION_IDLE_DAYS` (14),
`TOKEN_MAX_DAYS` (90), `LOGIN_RATE_PER_MINUTE` (10, per client address),
`REQUEST_RATE_PER_MINUTE` (120, per account), `MESSAGE_RATE_PER_MINUTE` (20, per account, the
routes that call the model), `MAX_BODY_BYTES` (32768), `TRUST_FORWARDED_FOR` (only behind a
proxy that appends the client address). Background runs: `BACKGROUND` (accept `/v1/tasks`
and run the worker; off by default), `TASK_TIMEOUT_SECONDS` (240, a background turn's
wall-clock limit), `TASK_LEASE_SECONDS` (120), `TASK_MAX_ATTEMPTS` (2, takeovers before a
task that stored nothing fails), `MAX_ACTIVE_TASKS` (3 per account), `TASK_POLL_SECONDS` (2).
Without
`uv sync` activating the environment, run the CLI as `uv run prepd ...`.

**Security events.** Both services write one JSON line per security decision on the
`baskd.security` logger: `{"event": "security", "action": "session.revoke", "outcome":
"success", "actor": "acct_...", "credential": "sess_..."}`. `actor` is an account id or
`anonymous`; `credential` is the *id* of a session or token. The line can only carry those
fields plus `provider`, `reason`, `kind`, `target` and `count`: never a token, a key, an email
body or provider text.

**Known limitations:** Google's sign-in for Prepd is in testing mode, so only addresses the
team has added can sign in, and a Google Calendar connection has to be renewed every 7 days;
the `prepd` executables are not signed with an Apple or Microsoft certificate (see
[Install prepd](#install-prepd)); the agent service runs one
instance, and its rate limits are kept in that instance's memory; no web interface; the model
path is evaluated only when a model key is configured; deleting an account is an operator
step, not a command.

## The API

Interactive docs at `/docs`, OpenAPI JSON at `/openapi.json`. The service is bound to **one**
calendar, chosen by configuration; clients never name a calendar.

| Method & path | Purpose | Success | Errors |
| --- | --- | --- | --- |
| `GET /health` | Liveness; reports which provider is active, which storage and issue tracker the HW3 workflow uses, and the auth mode (`shared` or `user`). Does not call any provider. | `200 {"status":"ok","provider":"google","version":"…","workflow_storage":"team3","workflow_issues":"team4","auth_mode":"user"}` | |
| `GET /ready` | Readiness: can requests succeed right now? Makes one cheap provider call (one event, one field). | `200 {"status":"ready","provider":"google","version":"…"}` | `503 {"status":"not_ready",…,"reason":"<error code>"}` |
| `POST /events` | Create an event | `201` + `Location` header + event | `422` invalid body, `400`, `403`, `502`, `503` |
| `GET /events/{id}` | Fetch one event | `200` event | `404`, `422` invalid id, `403`, `502`, `503` |
| `GET /events?from=&to=&limit=&cursor=` | List events overlapping a window, oldest first, paginated | `200 {"items":[…],"next_cursor":"…"\|null}` | `422` bad query, `400` bad cursor, `403`, `502`, `503` |
| `PUT /events/{id}` | Replace every client-editable field | `200` event | `404`, `422`, `400`, `403`, `502`, `503` |
| `DELETE /events/{id}` | Delete | `204` | `404` (also when already deleted), `403`, `502`, `503` |
| `POST /workflows/meeting-prep` | HW3: create the event, save its agenda in the configured storage, open a prep issue in the configured tracker ([below](#the-hw3-workflow-meeting-prep)) | `201 {"event":…,"document":…,"issue":…,"steps":[…]}` | `422` invalid body, `400`, `403`, `404` (unknown `event_id`), `502`, `503`; failures add `failed_step` and `completed` |

An event looks like:

```json
{
  "id": "k3m9…",                       // provider-assigned, opaque
  "title": "Sprint planning",
  "start": "2026-10-07T15:00:00Z",     // always UTC in responses
  "end":   "2026-10-07T15:30:00Z",
  "all_day": false,                    // read-only; true for all-day events that already exist in the calendar
  "description": null,
  "location": null,
  "web_link": "https://www.google.com/calendar/event?eid=…"   // link into the provider's UI, if any
}
```

`GET /events/{id}` reads without changing the event. Treat the id as opaque (1–1024
characters); a longer id returns `422 invalid_input`. A successful read returns the
same provider-neutral event shape above with UTC times and nullable optional fields.
Existing all-day events and individual recurring occurrences can be read. A missing,
deleted or cancelled event returns `404 not_found`. Provider authentication failures
return `502`; temporary unavailability returns `503` with `Retry-After: 5`.

To create or replace one, send `title`, `start`, `end` and optionally `description`, `location`.

`POST /events` creates one timed event on the configured calendar. The provider assigns its
opaque `id`; the response uses UTC timestamps and includes a `Location` header for
`GET /events/{id}`. The operation is **not idempotent**: repeating the same request creates
another event. The read-only `all_day` field is always `false` for events created through this
operation, and `web_link` may be `null` when the active provider does not offer a UI link.

```bash
curl -i http://127.0.0.1:8000/events \
  -H 'Content-Type: application/json' \
  -d '{"title":"Sprint planning","start":"2026-10-07T15:00:00Z","end":"2026-10-07T15:30:00Z"}'
```

Rules every client can rely on (each is enforced by a test):

- **Timestamps in must be ISO 8601 strings with an offset** (`…Z` or `…-04:00`); naive
  timestamps and numbers or numeric strings (Unix time such as `0`) are rejected with `422`,
  not guessed. **Timestamps out are UTC.** Sub-second precision is dropped, from event times
  and from the `from`/`to` bounds alike (Google ignores it in list bounds too).
- `end` must be strictly after `start`. `title` must be non-blank (≤ 1024 chars);
  `description` ≤ 8192 chars and `location` ≤ 1024 chars. Unknown fields in the body or query
  string are rejected (`422`), so a typo like `?form=` cannot silently return the wrong data.
- Listing uses **overlap semantics** on the half-open window `[from, to)`: an event is
  included when `event.end > from` and `event.start < to`. Either bound may be omitted.
  `limit` is 1-250 (default 50); `cursor` is opaque and only valid with the same `from`/`to`
  as the request that returned it: another window returns `400 invalid_input` (`limit`
  may change between pages).
- `PUT` is a full replacement: optional fields you omit (or send as `null` or `""`) are
  cleared, and the `id` never changes. The body is validated before the event is looked up,
  so an invalid body is `422` even for an unknown id.
- Every error has one shape, listed under [Errors](#errors) below.
- URL gotcha: a `+` in a query-string timestamp must be percent-encoded (`%2B`), or use `Z`.

### The HW3 workflow: meeting prep

`POST /workflows/meeting-prep` runs three fixed steps, each through a shared contract. The
implementations behind storage and the issue tracker are chosen by configuration (see
[Configuration](#configuration)); `DESIGN.md` has the reasoning.

| Step | Contract call | Reused when |
| --- | --- | --- |
| `create_event` | our calendar, `CalendarService.create` (or `get` with `event_id`) | `event_id` is given |
| `save_agenda` | `DocumentStorage.create("/baskd/meeting-prep/<event id>.md")` | the file exists (`ConflictError`): the first saved agenda wins |
| `create_issue` | `IssueProvider.create_issue("Prep: <title> [evt:<event id>]")` | an issue among the newest 100 carries the `[evt:<event id>]` tag |

```bash
curl -X POST localhost:8000/workflows/meeting-prep -H 'Content-Type: application/json' \
  -d '{"title": "Design review: HW3", "start": "2026-11-24T15:00:00Z",
       "end": "2026-11-24T15:30:00Z", "agenda": "1. Walk through DESIGN.md"}'
```

**On the deployed service.** It runs at `https://baskd-2h3zmmmvma-ue.a.run.app` and is private
to NYU: any NYU Google account can call it with an identity token (`docs/DEPLOYMENT.md` §4).

```bash
gcloud auth login                                  # sign in with your NYU account
URL=https://baskd-2h3zmmmvma-ue.a.run.app
TOKEN=$(gcloud auth print-identity-token)
curl -s -H "Authorization: Bearer $TOKEN" "$URL/health"   # shows the live storage and tracker
curl -s -X POST "$URL/workflows/meeting-prep" -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"title": "Try it", "start": "2026-12-10T15:00:00Z", "end": "2026-12-10T15:30:00Z",
       "agenda": "1. Check the three providers"}'
```

It writes to the team's test calendar, Dropbox and Trello. The verification runs, with the
records each one left in the providers, are in
[#68](https://github.com/samthropic/BASKD/issues/68).

Nothing is rolled back and the service never retries on its own. A failure returns the usual
error envelope plus the step that failed and what already exists:

```json
{"error": {"code": "provider_unavailable",
           "message": "Storage is temporarily unavailable. Earlier steps already ran: …",
           "retryable": false,
           "failed_step": "save_agenda",
           "completed": [{"step": "create_event", "id": "abc123", "reused": false}]}}
```

To finish, send the same body again with `"event_id": "abc123"`: the event is read instead
of created, and each finished step is found (`reused: true`) instead of repeated. Once
`completed` is non-empty, `retryable` is `false` and there is no `Retry-After`, even for a
transient failure: resending the original body unchanged would create a second event.
`provider_error` at `create_issue` means the issue may have been created; the resumed run
finds it by its tag before creating one. Error messages are BASK'D's own and fixed per
outcome; the other teams' messages are not passed through.

### Errors

Every non-2xx response has the body
`{"error": {"code": "<stable_code>", "message": "<human readable>", "retryable": false, "details": [...]}}`.
`retryable` is always present and says whether repeating the identical request may succeed.
It is `true` only for `provider_unavailable`; the last column below has the details.
`details` (per-field `loc`/`msg`/`type`, never your input echoed back) is present on request
validation failures (`422`, and `400` for malformed JSON). Branch on `code` and the status
(`invalid_input` is both the 422 and the 400 below);
the `message` is for people and may change. Messages are the service's own: provider error
text is never passed through. The codes are the ones Teams 2, 5 and 7 share in their joint
Calendar API contract, so a client can branch on them against any of the three services.

| `code` | HTTP | Kind of failure | When | Retry the same request? |
| --- | --- | --- | --- | --- |
| `invalid_input` | 422 | invalid input | Body, query or path breaks a rule above (missing field, naive or numeric timestamp, `end <= start`, unknown field, bad `limit`) | No: fix the request |
| `invalid_input` | 400 | invalid input | A malformed JSON body, a malformed cursor, a cursor reused with another `from`/`to`, replacing an all-day event or a recurring series, or a request the provider rejects as invalid | No: fix the request |
| `not_found` | 404 | missing resource | get/replace/delete of an id that does not exist or was deleted | No |
| `http_error` | 404 / 405 | missing resource / invalid input | Unknown route (404) or wrong method (405) | No |
| `access_denied` | 403 | access denied | The provider denied *the service* (bad or revoked key, calendar not shared, permission removed). The API has no caller identities, so this is the only denial it reports; an operator must fix it | No |
| `provider_unavailable` | 503 + `Retry-After: 5` | provider failure | A read or delete that timed out, hit a network error, a provider 5xx/429 or exhausted quota; a create or replace that never reached the provider or was rate-limited | Yes, after `Retry-After` (a repeated `DELETE` that already succeeded returns 404) |
| `provider_error` | 502 | provider failure | A create or replace that timed out, lost its connection or got a provider 5xx, so it may or may not have been applied; any other unexpected provider response | Not blindly: the outcome is unknown, so a retried create may duplicate. Re-read (`GET`/list) first |
| `internal_error` | 500 | bug | An unexpected exception in the service | No: report it with the `X-Request-ID` |
| `unauthorized` | 401 | access denied | `user` mode only: no user assertion, or one that is expired, altered or not signed by the agent service | No: the agent service must send a fresh one |
| `provider_not_connected` | 409 | access denied | `user` mode only: the acting user has not connected the provider(s) named in the message. Nothing else is used instead, and no workflow step has run | After `prepd connect <provider>` |
| `provider_reconnect_required` | 409 | access denied | `user` mode only: the user's stored access was revoked or expired at the provider. On a workflow it comes with `failed_step` and `completed` | After `prepd connect <provider>` |
| `session_required` | 403 | access denied | `/connections`: changing a connection with an access-token assertion | No: sign in |
| `oauth_state_mismatch`, `oauth_exchange_failed`, `scope_not_granted`, `invalid_provider_token`, `invalid_list` | 400 | invalid input | `/connections`: the connect request was unknown, expired, reused or started by another session; the provider refused the code; calendar access was unticked; a bad Trello token or list. Nothing is stored | Start the connect again |
| `connections_unavailable` | 501 | configuration | `/connections` on an API in shared-account mode, or a provider this deployment has no OAuth client for | No |
| `payload_too_large` | 413 | invalid input | A request body above `BASKD_MAX_BODY_BYTES` | No: send less |

A failed operation is never reported as a success, and a request rejected with 4xx before
reaching the provider (422, cursor 400) has made no change.

**Request ids and request logs.** Every response carries an `X-Request-ID` header: yours if
you send a well-formed one (`[A-Za-z0-9._:-]`, ≤ 128 chars), otherwise a fresh id. Each
request (except `/health`) writes one JSON log line on the `baskd.requests` logger:

```json
{"event": "request_failed", "operation": "get_event", "outcome": "failure", "status": 404,
 "error": "not_found", "category": "not_found", "provider_involved": true,
 "retryable": false, "method": "GET", "route": "/events/{event_id}", "request_id": "6f1c…",
 "latency_ms": 212.4, "release": "0.2.0+1a2b3c4", "trace_id": "4bf9…", "span_id": "00f0…"}
```

A success is `request_succeeded` with `"outcome": "success"` and no error fields. Success
lines are `INFO`, 4xx `WARNING`, 5xx `ERROR`; only `internal_error` carries a stack trace.
`trace_id` leads to the request's trace; metrics, traces and the dashboard are described in
[docs/OBSERVABILITY.md](docs/OBSERVABILITY.md).
Logs never contain request or response bodies, query strings, event ids (the route
*template* is logged), headers, credentials or provider error text. The Google adapter adds
its own line with the provider's HTTP status and `reason` codes for provider failures.

### Provider limitations reflected in the API

Discovered up front and encoded rather than papered over (details in `docs/REQUIREMENTS.md`):

- **No attendees.** A Google service account cannot invite attendees without domain-wide
  delegation, so the API has no attendee field at all instead of one that silently fails.
- **All-day and recurring events can be read, not created.** Existing all-day events show up
  with `all_day: true` and midnight-UTC bounds; recurring events are listed as individual
  occurrences. `PUT` refuses an all-day event or a whole recurring series with
  `400 invalid_input` and leaves it unchanged (otherwise Google would silently turn an
  all-day event into a timed one); a single occurrence, as returned by `GET /events`, can be
  replaced and only that occurrence changes. Creating either is a documented next step.
- **Deleting is not idempotent at the provider**: Google answers 410 for a second delete and
  may return a "cancelled" event on `GET`. Both are reported as `404 not_found`.
- **Google answers 404 both for "no such event" and "no such calendar / not shared".** Only
  the former can be a client error, so a 404 from *create* or *list* is reported as
  `403 access_denied` ("calendar not found or not shared"), while a 404 from
  get/replace/delete is `404 not_found`.

### The shared contract with Teams 2 and 5

Calendar Teams 2, 5 and 7 agreed on one shared contract for create, get, replace and delete.
It is published as the Python package
[`calendar-contract`](https://github.com/Airbus-A330/OSPSD-Calendar), and we depend on its
`v0.1.0-rc.1` tag (`[tool.uv.sources]` in `pyproject.toml`). `baskd/contract.py` presents any
of our providers through the package's `CalendarService` interface.
`tests/unit/test_contract_conformance.py` runs the package's conformance suite against it on
every `make check`. That suite checks the Python interface, not HTTP. The HTTP changes the
contract asks of us are issues #31 to #35. Every check in the suite passes, including the
one that a create or replace with an unknown outcome is not retryable (#35).

## Configuration

All settings are environment variables prefixed `BASKD_`, also read from a `.env` file in the
working directory. `.env.example` documents each one.

| Variable | Default | Meaning |
| --- | --- | --- |
| `BASKD_PROVIDER` | `memory` | `google` for the real provider; `memory` keeps events in process (lost on restart) |
| `BASKD_GOOGLE_CALENDAR_ID` | | Required with `google`. The shared test calendar's id (`…@group.calendar.google.com`) |
| `BASKD_GOOGLE_CREDENTIALS_FILE` | | Path to the service-account key JSON (keep it under `secrets/`, which is git-ignored) |
| `BASKD_GOOGLE_CREDENTIALS_JSON` | | Alternative to the file: the key's JSON inline (used by CI) |
| `BASKD_GOOGLE_TIMEOUT_SECONDS` | `10` | Per-call timeout to Google |
| `BASKD_LOG_LEVEL` | `INFO` | Level for the service's own loggers |
| `BASKD_LOG_FORMAT` | `text` | `json` writes Cloud Logging's structured format (set on Cloud Run) |
| `BASKD_GCP_PROJECT` | | Project that receives traces. Unset: spans are made (log lines keep a trace id) but not exported |
| `BASKD_COMMIT` | `unknown` | Commit the image was built from; the Dockerfile sets it. Logs report `release` as version + short commit |
| `BASKD_WORKFLOW_STORAGE` | `memory` | HW3 workflow storage: `team3` (Team 3's Dropbox package), `team1` (Team 1's Dropbox package), `memory`, or `failing` (every call fails, for the failure demo) |
| `BASKD_WORKFLOW_ISSUES` | `memory` | HW3 workflow issue tracker: `team4` (Team 4's Trello package), `memory`, or `failing` |
| `DROPBOX_APP_KEY`, `DROPBOX_APP_SECRET`, `DROPBOX_REFRESH_TOKEN` | | Required with `team3` or `team1`; both packages read the same three. Not prefixed, and **not read from `.env`**: export them, or run with `uv run --env-file .env` |
| `TRELLO_API_KEY`, `TRELLO_TOKEN`, `TRELLO_LIST_ID` | | Required with `team4`. Same rules as the Dropbox variables |
| `BASKD_AUTH_MODE` | `shared` | `shared`: the one developer account per vertical configured above (tests, CI, the HW1 to HW3 clients). `user` (Level 4.1): every `/events`, `/workflows` and `/connections` request needs a user assertion and runs on that user's own connections; the shared credentials above are neither required nor loaded |
| `BASKD_ASSERTION_PUBLIC_KEY` | | Required with `user`. PEM public key (EC P-256) of the agent service's signer; make the pair with `python -m baskd.identity <dir>`. Not a secret |
| `BASKD_TOKEN_ENCRYPTION_KEYS` | | Required with `user`. Fernet key(s) that encrypt provider tokens at rest, comma separated, newest first (`python -c "from baskd.connections.vault import generate_key; print(generate_key())"`). A secret, kept apart from the database |
| `BASKD_DATABASE_URL`, `BASKD_DB_PATH` | `baskd-connections.sqlite3` | Where `user` mode stores connections: a `postgresql://` URL (deployed) or a SQLite file |
| `BASKD_GOOGLE_OAUTH_CLIENT_ID`, `BASKD_GOOGLE_OAUTH_CLIENT_SECRET` | | Google OAuth client (Web application) for connecting a user's Calendar |
| `BASKD_DROPBOX_APP_KEY`, `BASKD_DROPBOX_APP_SECRET` | | Dropbox app for connecting a user's Dropbox |
| `BASKD_TRELLO_API_KEY` | | Trello Power-Up API key users authorize (public by design) |
| `BASKD_OAUTH_REDIRECT_URI` | `http://127.0.0.1:8765/callback` | The `prepd` client's loopback listener; registered exactly with Google and Dropbox. Never taken from a request |
| `BASKD_MAX_BODY_BYTES` | `65536` | Largest request body (`413 payload_too_large` above it) |

The service fails at startup with a readable message when `google` is selected but the
calendar id or credentials are missing, and when another team's implementation is selected
but its variables are not set. Switching storage from Team 3 to Team 1 is a change to
`BASKD_WORKFLOW_STORAGE` and nothing else.

> **Security note.** In `shared` mode the API itself has **no authentication**: anyone who
> can reach the port can edit the calendar the service is bound to. Run it on `127.0.0.1`, or
> private behind Cloud Run IAM as deployed. In `user` mode it accepts a request only with a
> user assertion signed by the agent service, and acts only on that user's connections; it
> should still stay private, so that only the agent service can reach it at all.

## Design in one picture

```mermaid
flowchart LR
    Client["HTTP client"] -->|JSON| Api["src/baskd/api/<br/>routes · DI · error envelope"]
    Api -->|"EventInput / ListEventsQuery<br/>(validated in models.py)"| Port["ports.py<br/>CalendarProvider protocol"]
    Port -.->|implemented by| Mem["providers/memory.py<br/>fake for tests & dev"]
    Port -.->|implemented by| Goo["providers/google.py<br/>only Google SDK importer"]
    Goo -->|HTTPS| GCal[("Google Calendar")]
    Mem & Goo -->|"Event (UTC) or<br/>baskd/errors.py exception"| Api
    App["app.py · create_app()<br/>settings.py → providers/__init__.py<br/>→ app.state.provider"] --> Api
```

Requests hit thin FastAPI handlers (`baskd/api`) that depend only on the
`CalendarProvider` interface (`baskd/ports.py`). Input is validated once, at the boundary,
by the strict `EventInput`/`ListEventsQuery` models; output is the tolerant, UTC-normalised
`Event` model (`baskd/models.py`). The concrete provider is chosen once in
`create_app()` (`baskd/app.py`) from settings and injected via `app.state` + `Depends`, so tests
pass the in-memory fake (or a failing stub) straight in. Providers translate their SDK's
failures into a small, provider-neutral exception hierarchy (`baskd/errors.py`) that one set of
exception handlers maps to HTTP. `baskd/providers/google.py` is the only module that imports
the Google SDK. [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) has the full module map, the
request sequence and the error-translation flow; [`AGENTS.md` §6](AGENTS.md#6-map-for-agents-what-to-touch-for-a-given-change)
has a "what to touch for a given change" table for teammates and their coding agents.

## Development

```bash
make check          # ruff check + ruff format --check + mypy (strict) + pytest, same as CI
make fmt            # auto-format and fix
uv run pytest --cov # coverage report (new code is expected to stay ≥ 90%)
```

CI (`.github/workflows/ci.yml`) runs the checks on every push and pull request, runs the real
Google integration tests when the repository secrets are configured (pushes to `main`,
same-repo PRs, manual dispatch), builds the Docker image, and installs the `prepd` wheel alone
to prove it runs without the services. Pushing a `v*` tag drafts a GitHub Release for a human
to review and publish (`.github/workflows/release.yml`): it builds the `prepd` wheel and the
executables for Linux, macOS and Windows, and attaches them with `SHA256SUMS` and build
attestations. `make package` and `make binary` build the same files locally.
The workflow itself, including review and release rules, is written down in
[`AGENTS.md`](AGENTS.md).

## License

See [`LICENSE`](LICENSE).
