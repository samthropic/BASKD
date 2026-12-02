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
| [`docs/SLO.md`](docs/SLO.md) | What we promise for `GET /events/{id}` (availability and latency SLOs), the burn-rate alert and the error budget policy |
| [`docs/NEXT_STEPS.md`](docs/NEXT_STEPS.md) | Prioritised backlog after Milestone 1 (Levels 3+, extensions, process) |
| [`docs/TEAM_AGREEMENT.md`](docs/TEAM_AGREEMENT.md) | How we work together (fill in and accept as a team) |
| [`AGENTS.md`](AGENTS.md) | Development workflow, review and release process; the "what to touch for a given change" map; the instructions coding agents follow in this repo |
| [`CONTRIBUTING.md`](CONTRIBUTING.md) | The five-step version of the above for a first contribution |

## Quick start

Requirements: **Python 3.12** (pinned in `.python-version`) and [`uv`](https://docs.astral.sh/uv/)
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
[`docs/product/BRIEF.md`](docs/product/BRIEF.md); design: [DESIGN.md](DESIGN.md#hw3-milestone-2-prepd).

**Try the deployed product** (no server to run): ask the team for a Prepd access key, then

```bash
git clone https://github.com/samthropic/BASKD.git && cd BASKD && uv sync --locked
export PREPD_AGENT_URL=https://baskd-agent-2h3zmmmvma-ue.a.run.app PREPD_KEY=<your key>
uv run prepd ask "What meetings do I have next week?"
uv run prepd ask "Set up a 30-minute retro next Friday at 2pm about launch feedback"
uv run prepd approve <proposal id>     # shows the exact changes first
```

Or hand a request off and come back to it (background runs, once enabled on the service):

```bash
uv run prepd ask --background "Prepare next Friday's retro"   # prints a task id; you can leave
uv run prepd tasks                    # * marks tasks that need you or finished since you looked
uv run prepd status <task id> --wait  # progress; waits until it needs you or finishes
uv run prepd cancel <task id> --task
```

The deployed agent writes to the team's shared test accounts (Google Calendar, Dropbox,
Trello); every user sees the same calendar (Level 4 is not done).

Three pieces: the `prepd` CLI ([`src/prepd`](src/prepd/README.md)), the agent service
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
# 4. use it
export PREPD_KEY=<key from step 2>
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
| `POST /v1/tasks` `{"text", "conversation_id"?}` | Hand a turn off: `202` with a task id, at once. A worker runs it; the user can disconnect. Optional `Idempotency-Key` header: a repeat returns the same task (`prepd ask --background`) |
| `POST /v1/tasks` `{"approve": {"proposal_id", "payload_hash"}}` | Run an approval in the background; same hash check as the approve route (`prepd approve --background`) |
| `GET /v1/tasks` | Your recent tasks; `attention: true` marks those that need you or finished since you last read them (`prepd tasks`) |
| `GET /v1/tasks/{id}` | `status` (`queued`, `running`, `needs_input`, `needs_approval`, `done`, `failed`, `cancelled`), `message`, progress `events`, the live `proposal` and its `expires_at` (`prepd status <id> [--wait]`) |
| `POST /v1/tasks/{id}/cancel` | Queued: cancelled, nothing ran. Running turn: stops before its next model call or read, and any proposal it made is withdrawn. Running approval: the changes finish and stay. Waiting for approval: the proposal is withdrawn (`prepd cancel <id> --task`) |

Every route but `/health` needs `Authorization: Bearer <access key>`; the service stores only
SHA-256 hashes of keys. Errors use the envelope below with codes `unauthorized` (401),
`not_found` (404, also for another user's ids), `proposal_changed`, `proposal_not_pending` and
`conversation_cancelled` and `event_exists` (409), `model_unavailable`, `agent_disabled`,
`writes_disabled` and `calendar_check_failed` (503). Background runs add
`conversation_busy` and `idempotency_key_reused` (409), `too_many_tasks` (429) and
`background_disabled` (503); a task that fails says why in `result.code` (`stopped`,
`interrupted`, `outcome_uncertain`, `model_unavailable`, ...).

Agent settings (`BASKD_AGENT_*`): `KEYS`, `ANTHROPIC_API_KEY`, `MODEL` (default
`claude-opus-5-5`, with server-side fallbacks on), `EFFORT`, `API_URL`, `API_AUDIENCE` (on Cloud
Run: call the private API with an identity token), `DB_PATH`, `DATABASE_URL` (a
`postgresql://` URL; wins over `DB_PATH`), `MAX_MODEL_CALLS` (6),
`MAX_TOOL_CALLS` (8), `TIMEOUT_SECONDS` (90), `PROPOSAL_TTL_MINUTES` (30), `DISABLE_AGENT`
(stop new model turns), `DISABLE_WRITES` (refuse approvals; nothing is written),
`BACKGROUND` (accept `/v1/tasks` and run the worker; off by default), `TASK_TIMEOUT_SECONDS`
(240, a background turn's wall-clock limit), `TASK_LEASE_SECONDS` (120), `TASK_MAX_ATTEMPTS`
(2, takeovers before a task that stored nothing fails), `MAX_ACTIVE_TASKS` (3 per user),
`TASK_POLL_SECONDS` (2). Without
`uv sync` activating the environment, run the CLI as `uv run prepd ...`.

**Known limitations:** one shared developer account per vertical (every user's meetings land
in the same calendar, Dropbox and Trello board; Level 4 is not done); the agent service runs one instance; no web interface; the model path is evaluated only when a model key is
configured.

## The API

Interactive docs at `/docs`, OpenAPI JSON at `/openapi.json`. The service is bound to **one**
calendar, chosen by configuration; clients never name a calendar.

| Method & path | Purpose | Success | Errors |
| --- | --- | --- | --- |
| `GET /health` | Liveness; reports which provider is active, and which storage and issue tracker the HW3 workflow uses. Does not call any provider. | `200 {"status":"ok","provider":"google","version":"…","workflow_storage":"team3","workflow_issues":"team4"}` | |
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

The service fails at startup with a readable message when `google` is selected but the
calendar id or credentials are missing, and when another team's implementation is selected
but its variables are not set. Switching storage from Team 3 to Team 1 is a change to
`BASKD_WORKFLOW_STORAGE` and nothing else.

> **Security note.** The API itself has **no authentication**: anyone who can reach the port
> can edit the calendar the service is bound to. Milestone 1 runs it on `127.0.0.1` only.
> Adding caller authentication is tracked in `docs/NEXT_STEPS.md`; do not expose the service
> publicly before that lands.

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
same-repo PRs, manual dispatch), and builds the Docker image. Pushing a `v*` tag drafts a
GitHub Release for a human to review and publish (`.github/workflows/release.yml`).
The workflow itself, including review and release rules, is written down in
[`AGENTS.md`](AGENTS.md).

## License

See [`LICENSE`](LICENSE).
