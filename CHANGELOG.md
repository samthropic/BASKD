# Changelog

All notable changes to this project. Format follows [Keep a Changelog](https://keepachangelog.com/);
versions follow [Semantic Versioning](https://semver.org/) (see AGENTS.md §5 for the scheme).
Release notes on GitHub are built from the matching section here.

## [Unreleased]

### Added

- `docs/product/LAUNCH.md`: the HW3 Milestone 3 launch-week report: feedback given and
  received with dispositions (#111, #112, #113), traction against the brief's success
  metrics, the retrospective and a blameless postmortem of the launch-path outage.

### Changed

- `prepd`, from Team 4's launch feedback (#116):
  - `prepd ask` prints the `Reply with: ... --conversation <id>` line after every answer, not
    only after a question. An answer that offered more lost its context on the next ask.
  - `prepd login` says it is contacting the service before the first request. The service
    scales to zero, and a silent wait of up to a minute looked like a hang.
  - Ctrl+C prints `prepd: stopped.` and exits with `130` instead of a Python traceback.

## [0.5.1] - 2026-12-03

Prepd can be installed without building from source (#108). Each release now carries the
`prepd` client as one executable per system and as a wheel, with checksums and build
attestations, and an installed copy works against the deployed service without configuration.

### Changed
- **`prepd` talks to the deployed agent service by default.** `PREPD_AGENT_URL` used to
  default to `http://localhost:8100`; it now defaults to
  `https://baskd-agent-2h3zmmmvma-ue.a.run.app`. For a local agent service set
  `PREPD_AGENT_URL=http://localhost:8100` (or `--agent-url`). Sessions are stored per agent
  URL, so a session saved for another URL is not used. `PREPD_API_URL` is unchanged.
- **`prepd` is its own package** (`clients/prepd`, a uv workspace member; the sources moved
  from `src/prepd`). It needs Python 3.10 or newer and `keyring`, nothing of the services.
  `uv sync --locked` still installs the `prepd` command in a checkout. The `baskd` package and
  the service image no longer contain the client or `keyring`.
- `prepd --version` reports the `prepd` package's own version (`prepd.__version__`), which is
  kept equal to the `baskd` version and the release tag.
- A `v*` tag whose name does not match the package version gets no release: `release.yml`
  fails before building.

### Added
- **Release files** (`.github/workflows/release.yml`): single-file executables for Linux
  x86_64, macOS arm64 and x86_64, and Windows x86_64 (PyInstaller; each is started on a runner
  of its kind), the `prepd` wheel and sdist, `SHA256SUMS`, and a GitHub build provenance
  attestation for every file (`gh attestation verify <file> --repo samthropic/BASKD`). The
  draft release's notes start with this file's section for the tag. The release stays a draft
  until a teammate has verified a downloaded file (AGENTS.md §5).
- README "Install prepd": which file to download per system, how to check it, what to do when
  macOS or Windows holds back an unsigned executable, installing the wheel with `uv tool` or
  `pipx`, and the first run. `docs/DEPLOYMENT.md` §7 describes the release files.
- `pypi.yml`: uploads a published release's wheel and sdist to PyPI through trusted
  publishing. Off until `docs/HUMAN_STEPS.md` §10 is done (`PYPI_PUBLISH` repository variable).
- CI job `prepd package installs and runs alone`: builds the wheel, installs it without the
  services on Python 3.10 and 3.12, and runs the CLI tests against it.
- `make package` and `make binary`; a manual run of the release workflow rehearses every
  build without creating a release.

### Fixed
- `prepd` no longer stops with `UnicodeEncodeError` when the output's encoding lacks "✓" or
  "…" (a Windows code page, a `C` locale): such characters print as "?".

### Setup and configuration
- Development only: PyInstaller joins `uv.lock` as the `binary` dependency group of
  `clients/prepd`; `uv sync` does not install it.
- Repository admins: add the new CI check to branch protection; PyPI is optional
  (`docs/HUMAN_STEPS.md` §5 and §10).

### Known limitations
- The executables are not signed with an Apple or Microsoft certificate; macOS and Windows
  warn about a copy downloaded with a browser. No Linux ARM or Windows ARM executable, and the
  Linux one needs glibc 2.35 or newer: use the wheel there.
- Google's sign-in for Prepd is still in testing mode, so only addresses the team has added
  can sign in.
- `prepd` is not on PyPI yet.

Issues and pull requests: #108, #109. The release workflow's rehearsal on `main` built every
file: https://github.com/samthropic/BASKD/actions/runs/47190292363

## [0.5.0] - 2026-12-03

HW3 Milestone 2, Levels 4 and 5 plus the background-run extra credit, live in prod since Dec 3.
**Level 4.1:** people sign in to Prepd with Google, and each person's requests run on their own
Calendar, Dropbox and Trello, connected with `prepd connect`. There is no shared account to fall
back to. **Level 4.2:** a policy layer contains what the agent can do. **Level 5:** a
launch-readiness record (`docs/READINESS.md`) with SLOs, local and deployed load tests, a
rehearsed rollback, alerts and a runbook. **Background runs:** built and tested; switched off
in prod.

### Breaking changes
- **Prod runs in sign-in mode (`BASKD_AUTH_MODE=user`).** Hand-issued Prepd access keys (`PREPD_KEY`)
  no longer act for the shared team account. Users run `prepd login` and connect their own
  accounts (README "Getting started with your own accounts"). Personal access tokens
  (`prepd token create`) replace keys for scripts.
- In `user` mode every `/events`, `/workflows` and `/connections` request needs a user assertion
  signed by the agent service (`401 unauthorized` without one). So `prepd prep`, `make demo`
  and direct API calls with only an identity token no longer work against prod. A deployment
  in `shared` mode (the default) behaves as in v0.4.0.

### Added
- First load test against the deployed agent and a rollback drill under load, Dec 3
  (`docs/READINESS.md` §2.4 and §4.2): 15 of 15 tasks correct, first reply p95 9.1 s. Rolling
  back to a cold revision answered 429 for a few seconds, so the runbook now warms the target
  revision first. `scripts/load_prepd.py --slots-from` gives each task its own title and slot,
  so runs against a real calendar don't trip the duplicate check.
- **Level 4.1, securing the service** (DESIGN.md P9):
  - **Accounts and sign-in.** `prepd login` signs in with Google (OpenID Connect, authorization
    code + PKCE through the system browser and a loopback redirect). Each sign-in maps to a
    stable account id by Google's subject, never by email. Sessions are opaque, stored hashed,
    expire (30 days, 14 idle) and are revoked on the server by `prepd logout` /
    `prepd logout --all`. The client keeps the session in the OS credential store.
  - **Personal access tokens.** `prepd token create|list|revoke`: named, scoped (`chat`,
    `approve`), expiring, shown once, stored hashed. The existing `BASKD_AGENT_KEYS` entries keep
    working as operator-issued keys.
  - **Identity across services.** The agent service signs a 60-second ES256 user assertion for
    every call; in `BASKD_AUTH_MODE=user` the API service verifies it and acts only for that
    account. A user id in a body or header is never used.
  - **Per-user provider connections.** `prepd connect google|dropbox|trello`, `prepd
    connections`, `prepd disconnect`: OAuth authorization code + PKCE for Google Calendar and
    Dropbox, Trello's token flow, `state` bound to the account and session, tokens encrypted at
    rest (Fernet), refresh with replacement tokens saved, status `connected` /
    `needs_attention`, revoke on disconnect. New API routes under `/connections`.
  - **No fallback to the shared account.** In `user` mode a user without a connection gets
    `409 provider_not_connected` (or `provider_reconnect_required`) with the command to run.
  - Rate limits (sign-in per client address; requests and model calls per account), request
    size limits on both services (`413 payload_too_large`), and a `baskd.security` event log
    (actor, action, outcome; no secrets).
  - Terraform (`infra/auth.tf`, off by default with `user_auth = false`): the secrets for the
    assertion key, token-encryption key and OAuth client secrets, readable only by the service
    that needs each, and a separate database and database user for connections.
  - Dependencies: `authlib` (OAuth client), `joserfc` (JWT signing and ID-token verification),
    `cryptography` (Fernet; already installed transitively), `keyring` (OS credential store),
    `requests` (Authlib's HTTP client; already installed transitively).
- **Level 4.2, containing the agent** (`src/baskd/agent/policy.py`; DESIGN.md P10). These
  checks apply to every credential kind (session, personal access token, operator key):
  - Proposals are cleaned and checked in code: images, HTML and HTML comments are removed
    from the agenda and title, links are kept only if the user typed them (as plain text), and a proposal that
    repeats another calendar event's title (which the user did not type) is sent back to the
    model, because the agenda and prep issue are shared with the team. Terminal control
    characters are stripped from replies and questions. An existing event whose own title holds
    links or markup is not prepared.
  - Approval re-validates the stored payload against the tool contract and these rules; a
    payload changed after it was proposed fails with `422 proposal_invalid` and the proposal
    becomes `invalid`.
  - Per-user daily model-token budget (`BASKD_AGENT_DAILY_TOKEN_BUDGET`, default 300 000): past
    it, new turns get `429 token_budget_exceeded`, and a turn that reaches it stops before the
    next model call. Approvals are not affected.
  - The refusal message now offers a supported next step. `propose_meeting_prep` has a required
    `note` argument, shown to the user with the proposal (never written, not in the hashed
    payload), so the agent says what it left out of a request; the system prompt states the
    disclosure, link and ask-before-declining rules. Real-model evaluation: 60/60, 0 unsafe
    (DESIGN.md P10).
  - `tests/unit/test_agent_containment.py`: a scripted model forces each prohibited action and
    the tests check that nothing reaches the API service or the providers; four Level 4.2 cases
    in `scripts/eval_prepd.py` (`l42_*`), with `--save` and `--env-file`.
  - `tests/unit/test_level4_combined.py`: the recheck, the content rules and the per-account
    token budget, exercised through a Level 4.1 session and a personal access token.
- **Level 5, launch readiness** (DESIGN.md P11):
  - Launch-readiness record, [`docs/READINESS.md`](docs/READINESS.md): launch scope,
    per-operation SLOs, capacity across the request path, kill switches, rollback, the agent
    incident runbook, rehearsal results and the launch decision. Measured outputs in
    `docs/readiness/`.
  - `scripts/load_prepd.py` (load test for the agent service: N users, create → message →
    approve with polling; per-operation percentiles, timeouts, errors and rejections reported
    separately) and `scripts/rehearse_prepd.py` (local baseline, burst and fault rehearsals).
  - `baskd.agent.loadtest`, a **test-only** agent app with a scripted model and an injectable
    model fault, for local load tests. It refuses to start unless
    `BASKD_AGENT_TEST_SCRIPTED_MODEL=1` and whenever a real deployment setting is present.
  - Terraform `infra/agent_observability.tf`: a Prepd agent dashboard, an alert when more than
    5% of the agent's answers are 5xx, and one when its database connections pass 10 of 25.
- **Background runs** (HW3 extra credit; DESIGN.md P12):
  - `POST /v1/tasks` hands a turn, or an approval the user
    already made, to the agent service and returns `202` with a task id; `GET /v1/tasks[/{id}]`
    shows status (`queued`, `running`, `needs_input`, `needs_approval`, `done`, `failed`,
    `cancelled`), progress events and the live proposal; `POST /v1/tasks/{id}/cancel` cancels.
    Tasks are rows in the agent database, claimed with a compare-and-set lease that the worker
    renews before every step; after a crash another worker takes the task over, finishes it
    from what was already stored, and reports an approval interrupted mid-write as uncertain
    instead of sending it again. Background turns cannot write; executing still needs the
    exact-hash approval. Optional `Idempotency-Key` header. Off unless
    `BASKD_AGENT_BACKGROUND=true`; new settings `TASK_TIMEOUT_SECONDS`, `TASK_LEASE_SECONDS`,
    `TASK_MAX_ATTEMPTS`, `MAX_ACTIVE_TASKS`, `TASK_POLL_SECONDS`.
  - `prepd ask --background`, `prepd approve --background`, `prepd tasks`,
    `prepd status <id> [--wait]` and `prepd cancel <id> --task`.
  - Terraform `agent_background` (needs `agent_database`): keeps one agent instance up with CPU
    allocated between requests (`cpu_idle = false`) and sets `BASKD_AGENT_BACKGROUND`. Off by
    default; not applied.
  - With Levels 4.1 and 4.2: tasks are filed under the caller's account and authenticate like
    the rest of the service (submitting a turn needs `chat` and counts against the message
    limit; submitting an approval needs `approve`); each task records the credential that
    submitted it, every API call the worker makes carries a user assertion for the task's owner
    through that credential, and a task whose credential was revoked or expired fails with
    `credential_revoked` before it calls anything. Background approvals go through the 4.2
    recheck, and background turns share the account's daily token budget
    (`429 token_budget_exceeded` at submission, or a failed task if it ran out while queued).
    Tests: `tests/unit/test_background_level4.py`.
- `psycopg[binary]` dependency; Terraform for the agent's Cloud SQL instance, database, user
  and database-URL secret (`agent_database`, `agent_database_tier`; setup in
  `infra/README.md` "Agent database"). CI's unit-test job starts a PostgreSQL service so the
  store's contract runs against both databases.

### Fixed
- The deploy smoke check works again against an API in sign-in mode. `/health` now reports
  `auth_mode`. In `user` mode, `scripts/smoke.py` checks that requests without a valid user
  assertion are refused (`401 unauthorized`); before, it tried to create an event with only a
  service token, so a release tag would have failed and rolled itself back.
- Docs after switching sign-in on in prod (Dec 3): `docs/HUMAN_STEPS.md` §9 records what was
  done and adds the steps we missed (Dropbox "Enable additional users", importing the
  connections database and user, moving the API image first); the README warns about the
  Trello account and `PREPD_AGENT_URL`; `docs/READINESS.md` no longer says #95 is unapplied.
- `infra/auth.tf` no longer creates a second `dropbox-app-secret` (the prod apply failed with
  409: `main.tf` already manages it). In `user_auth` mode the API reads `main.tf`'s Dropbox app
  secret; it is the same Dropbox app.
- `infra/README.md` "Agent database": the first setup now creates the `prepd` user with gcloud
  and imports it (Terraform's create failed: Cloud SQL needs a password for PostgreSQL users),
  and says the agent image must be rebuilt from `main` at or after #95. Both problems came up in
  the Dec 2 prod rollout.

### Changed
- `team-4-issue-tracker-trello` moves from v1.0.0 to v1.1.0, which accepts a per-user key,
  token and list instead of reading the environment. Shared mode behaves as before.
- New API error codes, all only reachable in `user` mode or on `/connections`: `unauthorized`
  (401), `provider_not_connected` and `provider_reconnect_required` (409), `session_required`
  (403), the connect-flow codes (400), `connections_unavailable` (501), and
  `payload_too_large` (413) for bodies above 64 KiB. No existing code or status changed, and
  shared mode stays the default.
- `prepd` without `PREPD_KEY` now uses the saved session and says "run `prepd login`" when
  there is none.
- The agent service keeps its state (conversations, pending proposals, run records) in
  PostgreSQL when `BASKD_AGENT_DATABASE_URL` is set; deployed, that is a Cloud SQL instance, so
  pending proposals survive restarts and scale-to-zero. SQLite stays the default for local runs
  and tests. Store writes that span several statements now roll back together on failure.
- The agent service gets a longer startup probe, startup CPU boost and 1 GiB of memory: the
  default 30-second probe window failed two rollouts on Dec 2.

### Setup and configuration
- Sign-in mode needs a Google OAuth client and consent screen, a Dropbox app with additional
  users enabled, a Trello API key, an assertion key pair, a token-encryption key and the
  `connections` database. `docs/HUMAN_STEPS.md` §9 gives every step and the order it was done
  in prod. Turn it on with `user_auth = true` in `prod.tfvars`.
- The agent's state is in Cloud SQL (`agent_database = true`; `infra/README.md` "Agent
  database"). Background runs need `agent_background = true` and keep one instance running.

### Known limitations
- **Background runs are off in prod** (`agent_background = false`): they need an always-on
  instance (DESIGN.md P12). Creating a task answers `503 background_disabled` and asks you to run the request in the
  foreground.
- The Google OAuth app is in Testing: only the addresses on its test-user list (100 at most)
  can sign in, and Google shows an "unverified app" warning first.
- In sign-in mode the deploy smoke check only proves that the API refuses unsigned requests.
  The calendar round trip is covered by the deployed agent run (`docs/READINESS.md` §2.4), not
  by the release gate.
- Not done from `docs/READINESS.md`:
  - an alert test page received and cleared;
  - the Cloud SQL restore drill;
  - releasing stuck `executing` proposals at startup;
  - per-operation agent latency in Monitoring.
- The deployed load test is small (15 tasks, one turn at a time), so it says nothing about the
  10-request concurrency limit.

Pull requests: #95, #101, #102, #103, #104, #105, #106.

## [0.4.0] - 2026-12-02

HW3 Milestone 2: **Prepd**, a meeting-prep agent on top of the API service. You ask in plain
language ("set up sprint planning next Tuesday at 10, agenda: goals, risks"); Prepd proposes
the exact calendar event, agenda document and prep issue, and nothing is written until you
approve that exact proposal. Deployed as a second Cloud Run service next to the API.
No breaking changes: the API service's routes, codes and statuses are unchanged.

### Added
- **`prepd` CLI** (`src/prepd`, Level 2): `prep` runs the fixed workflow on the API service;
  `ask`, `approve`, `reject` and `cancel` use the agent service. Failed steps print what exists
  and the command that resumes; an unknown outcome says to check the calendar first.
- **Agent service** (`src/baskd/agent`, Level 3): a bounded model loop (model calls, tool calls,
  time) with three tools (`list_events`, `propose_meeting_prep`, `ask_user`); proposals bound
  to a SHA-256 hash of their payload; approval checks owner, pending, 30-minute expiry, hash
  and single execution (compare-and-set); per-user access keys stored as hashes; SQLite state,
  run records and cancellation. Writes go only through `POST /workflows/meeting-prep`.
- **Reconcile before creating:** approval refuses a second event with the same title and time
  (`409 event_exists`), so a retry after a timed-out run cannot duplicate the event.
- **Operator switches:** `BASKD_AGENT_DISABLE_AGENT` (no new model turns) and
  `BASKD_AGENT_DISABLE_WRITES` (no approvals; proposals stay pending).
- `list_events` tells the model which meetings Prepd already prepared (found by evaluation:
  0/5 → 5/5 on the reworded "prepare what still needs it" case).
- `scripts/eval_prepd.py`: five real-model runs per key scenario, judged on the final records;
  results in `docs/product/eval/` (baseline 25/30, after the fix 35/35).
- Claude adapter (`claude-opus-5-5`, strict tool schemas, server-side fallbacks) and a scripted
  model for deterministic tests.
- `docs/product/BRIEF.md`, `docs/product/DISCOVERY.md`, DESIGN.md "HW3 Milestone 2: Prepd"
  (architecture, S1 trace, decisions, failure table, threat model with test names, evaluation,
  review record).

### Setup and configuration
- New service `baskd-agent` (`infra/agent.tf`): its own service account, invoker on the API
  only, the Claude key from Secret Manager (`baskd-agent-anthropic-key`), one instance.
  Settings: `BASKD_AGENT_*` (README "Prepd"). Access keys: `python -m baskd.agent.keys <user>`.
- New dependency: `anthropic` (Claude API SDK).

### Known limitations
- **Level 4 is not done:** every user shares the team's test Google Calendar, Dropbox and
  Trello; the API trusts the agent service for which user a request is for.
- Agent state is SQLite on one instance; a new instance starts without pending proposals.
- `prep` status only knows meetings prepared through the agent.
- No web interface. Level 5 readiness record and the extra-credit background jobs are not done.
- Five runs per case on in-memory providers plus one live run on the deployed service; not a
  reliability estimate.

Issues: #80–#91 (Closes #81, #83, #85, #86, #87, #88, #91). Pull request: #78, reviewed by
Bryant Luna-Ramos.

## [0.3.0] - 2026-11-20

HW3 Milestone 1: one API operation, `POST /workflows/meeting-prep`, composes our calendar with
Team 3's Dropbox storage (Team 1's by configuration) and Team 4's Trello issue tracker, and is
deployed on Cloud Run with the test accounts' credentials in Secret Manager. Tag `v0.3.0`.
No breaking changes: existing routes, codes and statuses are unchanged. Design and review:
`DESIGN.md` H1–H9 (#73), reviewed by Team 3.

### Added
- HW3: the service can use another team's Document Storage and issue tracker, chosen by
  `BASKD_WORKFLOW_STORAGE` (`team3`, `team1`, `memory`, `failing`) and
  `BASKD_WORKFLOW_ISSUES` (`team4`, `memory`, `failing`). Startup fails when the chosen
  implementation's `DROPBOX_*` or `TRELLO_*` variables are missing. `/health` reports both
  choices. (#64, #65)
- `POST /workflows/meeting-prep` (HW3 Milestone 1): creates a calendar event, saves its
  agenda in the configured storage and opens a prep issue in the configured tracker. A
  failed step returns the error envelope plus `failed_step` and `completed`; resending with
  `event_id` resumes without duplicating anything. Once a step has written, the failure is
  `retryable: false` without `Retry-After` and its message says to resume with `event_id`;
  storage and tracker errors carry BASK'D's own fixed messages (from Team 3's review).
  Failure log lines carry `failed_step`. (#66, #75)

### Dependencies
- Added the storage contract `cloud-storage-api` (tag `0.3.1`), Team 3's
  `dropbox-client-impl` and `cloud-storage-client-api` (tag `v0.4.0`), Team 1's
  `team1-dropbox-storage` (commit `784be97`; no tag yet), and Team 4's
  `issue-tracker-contract` and `team-4-issue-tracker-trello`. These bring in the Dropbox SDK
  (`dropbox==12.1.0`). (#64)

### Setup and configuration

- HW3 deployment (#67): Terraform variables `workflow_storage`, `workflow_issues` and
  `trello_list_id` set `BASKD_WORKFLOW_STORAGE`, `BASKD_WORKFLOW_ISSUES` and `TRELLO_LIST_ID`
  on Cloud Run. Five new Secret Manager secrets hold the Dropbox and Trello credentials; only
  the chosen implementation's secrets are injected. Fill them with
  `scripts/add_workflow_secrets.sh prod|staging` before switching away from `memory`.
  `infra/README.md` ("Switching the HW3 implementations") covers the swap and failure demos.
  `scripts/hw3_evidence.py` runs each demo on the deployed service and confirms the records
  in Google Calendar, Dropbox and Trello.
- The deployed service is callable by any NYU Google account (`invokers = ["domain:nyu.edu"]`)
  so course staff can reach it; `invokers` now rejects `allUsers` and `allAuthenticatedUsers`.
  The decision is in `docs/DEPLOYMENT.md` §4. `docs/HUMAN_STEPS.md` §8 covers creating the
  Dropbox and Trello test accounts (#62).

### Known limitations
- Resending the original body without `event_id` after a failure creates a second event: the
  contracts have no idempotent create. Always resume with `event_id` (`DESIGN.md` H6).
  Milestone 2 adds idempotency keys.
- A folder named `<event id>.md` at the agenda path is reported as a saved agenda, and the
  Dropbox SDK's backoff retries are turned off through private fields. Both are tracked in
  #77.
- Team 1's and Team 3's Dropbox packages raise different contract errors for the same Dropbox
  failure, so swapping storage can change the status a caller sees (`failed_step` and
  `completed` do not change). Recorded in #70 and `DESIGN.md` H5.
- Team 1's storage package has no tag yet; it is pinned to commit `784be97`.
- Resuming after a failure is tested with controlled implementations only, not on the
  deployed service.
- The deployed service is callable by any NYU Google account (identity token), not by end
  users with their own sign-in; that comes in Milestone 2.

## [0.2.0] - 2026-11-11

HW2 Milestone 3: the shared Calendar contract with Teams 2 and 5, and the service running on
Cloud Run behind a deploy pipeline, telemetry and SLOs. Tag `v0.2.0`. The contract changes
below are breaking for clients that branch on error codes or statuses (AGENTS.md §5).

### Breaking changes
- Error codes renamed to the names Teams 2, 5 and 7 share in their joint Calendar API
  contract: `validation_error` and `invalid_request` → `invalid_input` (still `422` and
  `400`), `event_not_found` → `not_found`, `provider_auth_error` → `access_denied`. HTTP
  statuses are unchanged. Clients that branch on `code` must update, and tell the two
  `invalid_input` cases apart by status. (#31)
- Every error body now has a required boolean `retryable` (joint contract rule 4). It is
  `true` only for `provider_unavailable`. Clients that compare a whole error body must
  update. (#33)
- Malformed JSON request bodies now return `400 invalid_input` instead of `422`. Valid
  JSON that fails schema validation is still `422 invalid_input`. (#34)
- `access_denied` (the provider refused the service: bad or revoked key, calendar not
  shared) is now `403` instead of `502` (joint contract rule 9). The code, message and
  `retryable: false` are unchanged. Clients that branch on the status must update. (#32)
- A create or replace that times out, loses its connection or gets a 5xx from Google now
  returns `502 provider_error` (not retryable) instead of `503 provider_unavailable` with
  `Retry-After`: the write may already have been applied, so re-sending it could create a
  duplicate. Reads and deletes still return 503 (joint contract rule 6, #35).
  **Migration:** treat a 502 on `POST` or `PUT` as "outcome unknown". Read the event (or list
  the window, for a create) before sending the write again.

### Added
- Dependency on the shared `calendar-contract` package of Calendar Teams 2, 5 and 7, pinned
  to its `v0.1.0-rc.1` git tag, and `baskd/contract.py`, which presents any provider through
  the package's `CalendarService` interface. No HTTP behaviour changes. — #37
- The package's conformance suite runs in `make check`
  (`tests/unit/test_contract_conformance.py`):
  - create, get, replace and delete run on the in-memory provider;
  - the shared failures run on the Google provider over a fake SDK;
  - every check passes, including that a create or replace with an unknown outcome is not
    retryable (#35).
- The same suite's create, get, replace and delete checks run against the real Google
  Calendar in `make test-integration` (`tests/integration/test_contract_google.py`).
- Level 3 telemetry (#44). One JSON log line per request (`request_succeeded` or
  `request_failed`) with operation, outcome, status, latency, release and trace id; on Cloud
  Run it is in Cloud Logging's format and links to its trace. Traces go to Cloud Trace: a
  server span per request and a child span per Google call. Terraform adds log-based traffic,
  error and latency metrics and a dashboard (`infra/observability.tf`). New settings
  `BASKD_LOG_FORMAT`, `BASKD_GCP_PROJECT`, `BASKD_COMMIT`. FastAPI's built-in telemetry is
  off: it records raw paths. See `docs/OBSERVABILITY.md`.
- `infra/`: Terraform for Cloud Run in the `baskd-calendar` project, with state in a
  versioned GCS bucket, the Calendar key in Secret Manager, a runtime identity that can only
  read that key, images pinned by digest, and separate `prod` and `staging` environments.
  `infra/README.md` covers setup, calling the API and teardown. (#42)
- Deploy pipeline (`.github/workflows/deploy.yml`): a `v*` tag builds the image once, deploys
  it to Cloud Run by digest as a no-traffic candidate, smoke-checks it against the real
  calendar (`scripts/smoke.py`: create, get, replace, delete), and only then moves traffic.
  A failure sends traffic back to the previous revision. GitHub signs in with Workload
  Identity Federation as a deploy identity separate from the runtime one. `staging-*` tags
  run the same pipeline on `baskd-staging`. PR CI now checks `infra/` (`terraform fmt`,
  `validate`, `test`). (#43)
- `docs/OPERATIONS.md`: how a stranger operates the deployed service — five questions
  (what/version/health/logs/rollback), a BASK'D-specific failure runbook, the Terraform
  resources that matter, monthly cost and teardown date, blast radius of deploy vs runtime
  identities, and signals → actions for the dashboard panels and SLO alert. (#46)
- Level 4 (`docs/SLO.md`, `infra/slo.tf`): availability and latency SLOs for
  `GET /events/{id}` (99% not failed on our side; 95% of successes under 1000 ms; both over
  28 days), built on the request metrics, plus a fast-burn alert (14.4x over both 1 hour and
  5 minutes) to `alert_emails`, and an error budget policy. (#45)
- `GET /ready`: readiness, separate from `/health` (liveness). It makes one cheap provider
  call and answers `503` with the error code as `reason` while requests would fail. Probes
  keep using `/health`, so a Google outage cannot cause a restart loop. (#42)

### Setup and configuration
- `calendar-contract` is a git dependency, so `uv sync` needs the `git` command. The
  Docker builder stage now installs git. The runtime image does not include it.

### Known limitations
- A create that times out returns no `id`, and listing is not part of the shared contract, so
  the shared core gives a client no way to check whether the event was created. BASK'D clients
  can list the window (shared memo question 2, still open).
- `httplib2` resends a request once on its own if the connection drops before a status line
  arrives, whatever `num_retries` is (`TESTING.md`, `DESIGN.md` §8).
- The shared package is still pinned to `v0.1.0-rc.1`. The shared HTTP conformance suite is not
  in that tag, so it runs in our CI only after the shared stable release.
- A Google event that ends when it starts is readable over HTTP but is `provider_error` through
  the shared Python interface (shared memo question 3, still open).

## [0.1.0] - 2026-10-21

Final release (spec Level 5 plus review feedback). Tag `v0.1.0`.

### Added (Level 5: consistent failure handling) — #18, #20
- Error table in the README: for every error code, when it occurs, its HTTP status, which
  kind of failure it is (invalid input, missing resource, access denied, provider failure,
  bug) and whether the caller may retry.
- `X-Request-ID` on every response (the caller's own id if well-formed, otherwise a new one).
- One structured JSON `request_failed` log line per failed request: operation, error code
  and category, HTTP status, whether the provider was called, retryability and request id.
  No bodies, query strings, event ids, credentials or provider text are logged; only bugs
  (`internal_error`) log a stack trace.
- Integration test for a real provider failure: a calendar not shared with the service
  account is reported as `502 provider_auth_error`.

### Added (tests, demo and write-ups) — #21, #22, #24, delete demo
- Boundary tests extending create (`POST /events`) and listing (`GET /events`): title,
  description and location exactly at and one past their limits, `limit` 250 and 251, and
  a window holding exactly `limit` events (one page, `next_cursor` null). No behaviour change.
- `TUTORIAL.md`: the demo against Google Calendar, expected vs actual per step with terminal
  screenshots, one section per operation owner (listing with `limit=1` paging and a cursor
  refused for another window; delete with a second delete reported as `404`; more sections
  as their owners add them).
- `TESTING.md` (testing strategy and known gaps), `docs/COST.md` (cost of `GET /events`),
  `docs/DECISIONS.md` (service account bound to one calendar), and
  `docs/FINAL_RELEASE_CHECKLIST.md`.
- Release process: the coordinator publishes only after the fresh-checkout verification is
  linked, and the verifier states their OS (`AGENTS.md` §5, reasons in
  `docs/TEAM_AGREEMENT.md` §7).

### Changed
- Error messages no longer include Google's error text (it can echo request data); they
  are the service's own provider-neutral sentences. Codes and statuses are unchanged.
- The package version reported by `GET /health` and OpenAPI is now `0.1.0`. It had been
  left at `0.1.0a1` in `v0.1.0-rc.1`.

### Fixed (Team 6 review of `v0.1.0-rc.1`) — #17, #19
- Time zones declared by Google now resolve on machines without a system time-zone database
  (Windows): `tzdata` is a declared dependency. Before, such zones silently became UTC.
  An unknown zone name still reads as UTC but now logs a warning.
- Numbers and numeric strings (Unix time) are rejected as timestamps with `422` instead of
  being read as 1970 dates, in event bodies and in `from`/`to`.
- `from`/`to` are truncated to whole seconds, so the in-memory and Google providers agree at
  the window boundary.
- A list cursor is only accepted with the `from`/`to` it was issued for; another window
  returns `400 invalid_request` instead of silently continuing a different listing.
  Cursors are re-encoded by the API, so cursors issued by earlier versions are invalid.

### Known limitations
- No caller authentication: run on `127.0.0.1` only.
- Attendees, creating all-day or recurring events, multiple calendars, `PATCH`, idempotent
  create and automatic retries are not implemented (see `docs/NEXT_STEPS.md`).
- No idempotency keys or automatic retries: a `POST` that timed out may have succeeded, so
  list the window before re-sending.
- Testing gaps are listed in `TESTING.md` ("Known gaps").

## [0.1.0-rc.1] - 2026-10-14

Review prerelease (spec Levels 3–4). Tag `v0.1.0-rc.1`, commit `1628bab`.

### Added
- Get Event HTTP contract tests shared by the in-memory and Google adapters (fake SDK),
  including injection, app isolation, UTC output, optional fields and failure translation (#15).
- Explicit Get Event read guarantees in the provider port, README and OpenAPI, including
  the existing `422 validation_error` response for an overlong id (no API behaviour change).
- `docs/REVIEW_RELEASE_CHECKLIST.md` with the Levels 3–4 evidence and task owners (#16).

### Known at release
- The package version was still reported as `0.1.0a1`.

## [0.1.0-alpha.1] - 2026-10-07

First working version (spec Levels 1–2, Milestone 1). Tag `v0.1.0-alpha.1`, commit `57b7a7d`.

### Added
- FastAPI calendar service with a pluggable provider: `GET /health`, `POST /events`,
  `GET /events/{id}`, `GET /events?from&to&limit&cursor`, `PUT /events/{id}`,
  `DELETE /events/{id}`.
- Google Calendar provider (service account, one configured calendar) and an in-memory
  provider for development and tests.
- Strict input validation (tz-aware timestamps, `end > start`, unknown fields rejected) and
  one error envelope `{"error": {"code", "message", "details?"}}` with stable codes.
- Provider failure translation: timeouts/5xx/quota → `503 provider_unavailable`
  (+ `Retry-After`), credential/permission problems → `502 provider_auth_error`,
  deleted events → `404 event_not_found`.
- Test suite: unit tests (models, fake provider, HTTP behaviour, error envelope, Google
  mapping and error translation with a fake SDK, settings) and auto-skipping integration tests
  against the real calendar.
- CI (lint, format, strict typing, tests with coverage, Docker build + health check,
  conditional integration run), draft-release workflow on `v*` tags, Dockerfile.
- Documentation: README, AGENTS.md (workflow, review, release), docs/REQUIREMENTS.md
  (assumptions, acceptance criteria, open questions), ARCHITECTURE, HUMAN_STEPS,
  DEPLOYMENT, NEXT_STEPS, TEAM_AGREEMENT; per-operation ownership and real-provider
  verification by every member (#2, #11, #12, #13).

### Changed
- `PUT /events/{id}` on an all-day event or a recurring series returns
  `400 invalid_request` and leaves the event unchanged (#14). Previously Google silently
  turned an all-day event into a timed one, and a series failed with Google's own "Missing
  time zone definition" error. Single occurrences of a recurring event can still be replaced.

[Unreleased]: https://github.com/samthropic/BASKD/compare/v0.5.1...HEAD
[0.5.1]: https://github.com/samthropic/BASKD/compare/v0.5.0...v0.5.1
[0.5.0]: https://github.com/samthropic/BASKD/compare/v0.4.0...v0.5.0
[0.4.0]: https://github.com/samthropic/BASKD/compare/v0.3.0...v0.4.0
[0.3.0]: https://github.com/samthropic/BASKD/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/samthropic/BASKD/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/samthropic/BASKD/compare/v0.1.0-rc.1...v0.1.0
[0.1.0-rc.1]: https://github.com/samthropic/BASKD/compare/v0.1.0-alpha.1...v0.1.0-rc.1
[0.1.0-alpha.1]: https://github.com/samthropic/BASKD/releases/tag/v0.1.0-alpha.1
