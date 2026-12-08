# prepd: the terminal interface

`prepd` is how a person uses Prepd from a terminal. It only calls our two services and shows
what they answer:

- `prepd prep` runs the **fixed** meeting-prep workflow on the **API service**
  (`POST /workflows/meeting-prep`): calendar event, agenda document, prep issue.
- `prepd ask`, `prepd approve` and `prepd reject` talk to the **agent service**: you ask in
  plain language, the agent proposes changes, and nothing is written until you approve that
  exact proposal.
- `prepd ask --background`, `prepd tasks`, `prepd status` and `prepd cancel --task` hand work
  to the agent service and let you come back to it later.

The CLI holds no product rules. Validation, approval and execution happen in the services,
so a client that skips `prepd` gets the same checks.

## Install

`prepd` is its own package: it needs Python 3.10 or newer and one dependency (`keyring`), and
nothing of the services. Each [GitHub Release](https://github.com/samthropic/BASKD/releases/latest)
carries it as a single-file executable for Linux, macOS and Windows (no Python needed) and as
a wheel, with `SHA256SUMS` and build attestations to check a download. The steps for each
system are in the repository README,
["Install prepd"](https://github.com/samthropic/BASKD#install-prepd). With Python:

```bash
uv tool install https://github.com/samthropic/BASKD/releases/download/v0.5.1/prepd-0.5.1-py3-none-any.whl
# or: pipx install <the same URL>
prepd --version
```

An installed `prepd` talks to the deployed agent service, so the first run is `prepd login`,
`prepd connect google|dropbox|trello`, `prepd ask "..."`, `prepd approve <proposal id>`
(see "Your account" below).

## From a checkout, against local services

```bash
uv sync --locked          # installs the `prepd` command into the project's environment
make run-memory           # API service on http://localhost:8000, in-memory calendar/storage/issues
```

In another terminal:

```bash
uv run prepd prep --title "Sync with Team 5" \
  --start 2026-12-08T15:00:00-05:00 --end 2026-12-08T15:30:00-05:00 \
  --agenda "- contract mismatches"
```

```text
Preparing the meeting: calendar event, agenda document, prep issue…
✓ Calendar event created  Sync with Team 5  2026-12-08T20:00:00Z → 2026-12-08T20:30:00Z  (id b93d…)
✓ Agenda document saved  /baskd/meeting-prep/b93d….md
✓ Prep issue created  Prep: Sync with Team 5 [evt:b93d…]
Meeting prepared.
```

When a step fails, `prepd` says which one, what already exists, and the next step. For a
failure that may be temporary it prints the exact command that resumes the run without
creating a second event:

```text
✗ Agenda document failed: Storage is temporarily unavailable. …
✓ Calendar event done  96f6…
NEXT STEP: retry in a few seconds. Resume with:
  prepd prep --title 'Sync with Team 5' --start … --end … --agenda '- contract mismatches' --event-id 96f6…
```

(To see this yourself, run the API with `BASKD_PROVIDER=memory BASKD_WORKFLOW_STORAGE=failing`.)

## Talking to the agent

Against the deployed service, sign in (`prepd login`) and skip the two exports. Against a
local agent service (repository README, "Running it yourself"), make an access key with
`python -m baskd.agent.keys`, then:

```bash
export PREPD_KEY=<your key>
export PREPD_AGENT_URL=http://localhost:8100      # without it, prepd uses the deployed service

uv run prepd ask "Schedule a 30-minute sync with Team 5 next Tuesday at 3pm and prep it"
# conversation: c1…
# · list_events ok: 2 events
# Proposal p1… (pending): …
#   1. calendar  create event  'Sync with Team 5'  …
#   2. storage  save agenda  '/baskd/meeting-prep/…'
#   3. issues  create issue  'Prep: Sync with Team 5 …'
# Approve: prepd approve p1…   Reject: prepd reject p1…

uv run prepd approve p1…      # shows the changes again, asks [y/N], then applies them
uv run prepd ask "Make it 4pm instead" --conversation c1…
```

`prepd approve` sends the version (`payload_hash`) of the proposal it just showed you, so the
service applies exactly what you saw; if the proposal changed in the meantime it refuses.

## Your account

`prepd login` signs you in with Google in your browser and keeps the session in your
operating system's credential store; `prepd logout` (or `--all`) ends it on the server.
`prepd connections`, `prepd connect google|dropbox|trello` and `prepd disconnect <provider>`
manage your own provider accounts; `prepd whoami`, `prepd sessions` and
`prepd token create|list|revoke` cover the rest. The browser steps come back to
`127.0.0.1:8765` on your machine. The full walk-through is in the repository README,
"Getting started with your own accounts". These commands need a deployment with sign-in
switched on, which the deployed service is. A session belongs to one agent URL: after
changing `PREPD_AGENT_URL`, sign in there too.

## Handing work off

When the agent service runs background tasks (`BASKD_AGENT_BACKGROUND=true`), you can hand a
request off, close the terminal and come back:

```bash
uv run prepd ask --background "Prepare Friday's design review"
# Handed off: task t1… (queued), conversation c1….
# You can close this terminal; the task keeps running on the agent service.

uv run prepd tasks
# * t1…  needs_approval turn    2026-12-02 20:00  Prepare 'Design review' (…)
# * needs you or finished since you last looked: prepd status <id>

uv run prepd status t1…          # progress lines, the proposal, and the approve command
uv run prepd status t1… --wait   # or wait here until it needs you or finishes
uv run prepd approve p1…         # approval is still yours, of the exact version shown
uv run prepd approve p1… --background   # or run the approved changes as a task
uv run prepd cancel t1… --task
```

A background task never changes your calendar, documents or issues by itself: it stops at
`needs_approval` (or `needs_input` with a question; answer with `prepd ask "..."
--conversation c1… --background`). If the service restarts mid-task, another worker takes
it over; a change whose result became unknown is reported, never sent twice.

## Configuration

| Setting | Flag | Default |
| --- | --- | --- |
| `PREPD_API_URL` | `--api-url` | `http://localhost:8000`. Only `prepd prep` calls the API, and only a local or shared-account API accepts it |
| `PREPD_AGENT_URL` | `--agent-url` | `https://baskd-agent-2h3zmmmvma-ue.a.run.app`, the deployed agent service. For a local stack: `http://localhost:8100` |
| `PREPD_KEY` | `--key` | none. A personal access token for scripts; without it the session saved by `prepd login` is used |
| `PREPD_CREDENTIALS_FILE` | | none. Keep the session in this file (owner-readable only) instead of the OS credential store, for machines without one |
| `PREPD_API_TOKEN` | `--api-token` | none; a bearer token for a private API (`gcloud auth print-identity-token`) |

Exit codes: `0` done, `1` the service reported an error (for `prepd status`: also a task that
failed or was cancelled), `2` usage error, `3` a service could not be reached, `130` stopped with Ctrl+C.

## Tests and builds

`uv run pytest tests/prepd` runs the CLI against a fake transport: no network, no services.
`make package` builds the wheel and sdist into `dist/`, and `make binary` the single-file
executable for the machine you are on (`prepd.spec`, PyInstaller). The released files are
built by `.github/workflows/release.yml`. The version lives in `src/prepd/__init__.py`.
