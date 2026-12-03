# Prepd launch readiness (HW3 Milestone 2, Level 5)

One record for the launch decision. Every claim links its evidence. Where the evidence does
not exist yet, the row says **not done** and names a proposed owner.

| | |
| --- | --- |
| **Release candidate** | `main` at `b902fb8` (Levels 4.1, 4.2, 5 and background runs, #95, #101–#103). Since Dec 3 both services run the image built from `0937685` (`sha256:0221873…`; #103 changed only Terraform), with Cloud SQL state and Google sign-in on. The local measurements (§2.2, §2.3, §5.1) were taken before that, on the combined branch; §2.4 and §4.2 were measured on prod on Dec 3 |
| **Environment measured** | Local only: one macOS laptop (Apple Silicon), Python 3.12, one uvicorn worker per service, API on the memory provider, agent on the test-only scripted model (§2.1) |
| **Deployed product** | Agent `baskd-agent` at https://baskd-agent-2h3zmmmvma-ue.a.run.app (public, Prepd access keys, max 1 instance, concurrency 10, `claude-opus-5-5`); API `baskd` (private, identity tokens). Project `baskd-calendar`, region `us-east1` |
| **Record written** | 2026-12-02 (Arda, with Claude Code). Owners below are **proposals**; each owner accepts or swaps (AGENTS.md §1) |

Contents: [1. Launch and criteria](#1-launch-definition-and-acceptance-criteria) ·
[2. Load test](#2-load-test) · [3. Capacity](#3-capacity-across-the-request-path) ·
[4. Operational controls](#4-operational-controls) · [5. Rehearsals](#5-rehearsals) ·
[6. Launch decision](#6-launch-decision)

## 1. Launch definition and acceptance criteria

### 1.1 Who and how much

- **Audience.** Students of other teams in launch week (Dec 2–6), starting with our sister
  teams 2 and 5, who share the calendar contract with us. Since Dec 3 people sign in with
  Google (Level 4.1). The Google OAuth app is in Testing, so only the addresses on its
  test-user list (100 at most) can sign in: that list is the admission control. Until Dec 3,
  access was by access key issued by hand (`python -m baskd.agent.keys <user>`).
- **Simultaneous users we promise: 10.** Reasoning: two sister teams of about 5 plus our own
  team, trying the product during the same class or demo slot. We test 3x that as a burst.
- **Traffic mix per active user** (the `prepd` CLI journey, `clients/prepd/src/prepd/cli.py`): one meeting-prep
  task every 100 s while active (create conversation → message → show → approve → show), a
  10 s human review before approving, and a status read of the latest proposal every 2 s in
  between (a watcher; the CLI's `show`). For 10 users that is **6 tasks started per minute**
  and about **5 ordinary reads per second**; reads dominate requests, agent turns dominate
  work. Retryable answers (`503`, `429`) to create/message are retried once after 2 s.
- **Test duration: 15 minutes** at the promised workload (≈ 90 tasks), plus a 3x burst
  (30 users, back-to-back tasks, 3 minutes) and the rehearsals in §5.

### 1.2 SLIs and SLOs, per operation

Measured by `scripts/load_prepd.py` from the client side (so queueing and the network count),
per operation; percentiles are nearest-rank. Timeouts are counted as failures and listed next to
the percentiles, never dropped. Deliberate rejections (`429`, `503 agent_disabled` /
`writes_disabled`) are reported separately and excluded from the error ratio, but a task that
was rejected is a task that did not complete.

| Operation (what the user waits for) | SLI | Launch objective | Why this number |
| --- | --- | --- | --- |
| **Ordinary reads**: `GET /v1/proposals/{id}`, `POST /v1/conversations` | latency of successful answers; share of 5xx + timeouts | p95 ≤ 300 ms, p99 ≤ 1 s; < 1% unexpected failures | No model involved: one or two indexed queries. The API's own read SLO is 1 s at 99% (`docs/SLO.md`) |
| **Time to the agent's first reply**: `POST .../messages` | latency of the turn (the agent does not stream, so the first useful reply *is* the end of the turn); timeouts at 120 s client / 90 s server | p95 ≤ 15 s, p99 ≤ 30 s; < 1% unexpected failures | Measured with the real model: mean 4.8 s, max 7.1 s over 35 runs ([eval](product/eval/after-prep-field.json)); 2x headroom for a busy instance |
| **Full task completion** (create → reply → approve → verified), *excluding* the human review wait, which is reported separately | wall time per correct task | p95 ≤ 45 s | The handout's example; turn + approval with three real providers |
| **Approval execution**: `POST /v1/proposals/{id}/approve` | latency; outcome | p95 ≤ 10 s; every approval ends `executed` or `failed` with an outcome, never stuck in `executing` | Three provider writes plus one calendar read; Google's own p95 was under 1 s (`docs/SLO.md`) |
| **Correctness** | correct tasks / attempted supported tasks. *Correct* = proposal `executed`, `outcome.ok`, an event id, and (locally) that event read back from the API with the proposed title | ≥ 95% in the model eval; 100% of non-rejected tasks under load | Eval: 35/35 after the prep-field fix ([after-prep-field.txt](product/eval/after-prep-field.txt)) |
| **Availability** | share of agent answers that are not 5xx | 99% over the launch week (Dec 2–6), from Cloud Run's request count | A 15-minute local run cannot establish this; the alert in §4.3 watches it |
| **Saturation** | agent turns in flight; in-flight tasks; Cloud Run concurrent requests vs 10; DB connections vs 25; model spend | Turns in flight drain back to 0 after a burst; spend under the §3 budget | §3 |

## 2. Load test

### 2.1 Tool and setup

- [`scripts/load_prepd.py`](../scripts/load_prepd.py) drives the agent service with N users over
  a duration and reports, per operation, p50/p95/p99/max, timeouts, unexpected errors,
  rate-limit rejections and deliberate rejections separately, plus incoming and completed RPS,
  tasks started and completed per minute, in-flight tasks and agent turns, and the sample
  size. Outputs are JSON (with a per-minute timeline) and a text table.
- [`scripts/rehearse_prepd.py`](../scripts/rehearse_prepd.py) starts both services locally and
  runs the load, optionally injecting a fault on a timetable.
  - API: `uvicorn baskd.app:create_app --factory` with `BASKD_PROVIDER=memory` and the memory
    storage and issue tracker.
  - Agent: `uvicorn baskd.agent.loadtest:create_load_test_app --factory`, the **test-only**
    hook ([`src/baskd/agent/loadtest.py`](../src/baskd/agent/loadtest.py)). Its model behaves
    like the measured runs (two calls per turn, `list_events` then `propose_meeting_prep`), each
    call sleeping a uniform **2.0–3.0 s** (measured: 4.76 s mean per 1.86-call turn). It refuses
    to start unless `BASKD_AGENT_TEST_SCRIPTED_MODEL=1` and whenever a Claude key, database URL,
    API audience or `K_SERVICE` is present (`tests/unit/test_agent_loadtest.py`).
  - Agent state in a SQLite file. No model money, no Google, Dropbox or Trello calls.

**What this does and does not establish.** It measures our code's behaviour under the promised
concurrency: the store's single connection and lock, the thread pool, the approval path and the
duplicate check, with model time simulated. It does not measure Cloud Run (cold starts, the
10-request concurrency limit and its queue, CPU throttling), Cloud SQL latency, the real
model's latency spread or rate limits, or the providers. Approval latencies here are
milliseconds because the providers are in memory; deployed they are seconds.

### 2.2 Results at the promised workload

10 users, 900 s, one task per user every 100 s, a read every 2 s, 10 s review, model calls
2.0–3.0 s. Output: [`readiness/baseline-10users-15min.txt`](readiness/baseline-10users-15min.txt)
and [`.json`](readiness/baseline-10users-15min.json) (with the per-minute timeline). Command:

```bash
uv run python scripts/rehearse_prepd.py baseline --users 10 --duration 900 --task-interval 100 \
  --poll-interval 2 --approval-wait 10 --ramp 60 --bucket 60 --out docs/readiness/baseline-10users-15min
```

| Measure | Result | Objective | Met? |
| --- | --- | --- | --- |
| Requests (sample) | 4,445 in 900.7 s: **4.94 RPS incoming, 4.94 RPS completed** | — | — |
| Unexpected errors + timeouts | **0 of 4,445** (0.00%); 0 rate-limited; 0 rejected | < 1% | yes |
| Tasks | **90 started (6.0/min), 90 correct (6.0/min), 100%**; each verified by reading the event back from the API | 100% under load | yes |
| In flight | tasks mean 1.52, max 3; agent turns mean 0.52, max 1 | Little's law predicted 1.6 and 0.5 (§3) | matches |
| Ordinary reads (n = 4,265) | p50 2 ms, **p95 6 ms, p99 7 ms**, max 65 ms | p95 ≤ 300 ms, p99 ≤ 1 s | yes (locally) |
| Time to first reply (n = 90) | p50 5.09 s, **p95 5.91 s, p99 5.98 s**; 0 timeouts | p95 ≤ 15 s | yes (simulated model) |
| Task completion excl. review (n = 90) | p50 5.10 s, **p95 5.93 s, p99 6.01 s** | p95 ≤ 45 s | yes (simulated model, memory providers) |
| Approval execution (n = 90) | p50 9 ms, p95 17 ms, p99 22 ms; all `executed` | p95 ≤ 10 s | yes (memory providers) |
| Proposals left behind | 90 `executed`, none `pending` or `executing` | none stuck | yes |

**Reading it.** The turn time is almost all the simulated model (2 × 2.5 s); our own code adds
tens of milliseconds per turn, and reads stay in single-digit milliseconds while turns run,
because each handler runs in its own worker thread and the store lock is held only per
statement. So at this load the agent service is not the bottleneck; the model and the
providers are, and those are exactly what this run does not measure. 90 tasks is a small sample:
the p99 of a 90-sample run is its second-slowest task, so it says nothing about rare slow
outcomes. One run, not repeated.

### 2.3 Burst: 3x the users, all at once

30 users start together and run tasks back to back (no think time, 2 s review) for 180 s:
[`readiness/burst-30users-3min.txt`](readiness/burst-30users-3min.txt) / [`.json`](readiness/burst-30users-3min.json).

```bash
uv run python scripts/rehearse_prepd.py burst --users 30 --duration 180 --approval-wait 2 \
  --bucket 30 --out docs/readiness/burst-30users-3min
```

- 3,895 requests (20.8 RPS), **779 tasks started and 779 correct (249/min, 41x the promised
  6/min)**, 0 errors, 0 timeouts. Agent turns in flight: mean 20.9, **max 30**.
- First reply p50 5.06 s, p95 5.72 s, p99 5.86 s; reads p95 3 ms, p99 41 ms; approvals p95 18 ms.
- Per 30 s, tasks started stayed flat at 121–149 and every bucket finished what it started; the
  last bucket drained the 30 in-flight tasks to zero. No queue built up.

**What this changes.** Locally we did not find a breaking point: uvicorn's thread pool (40)
is larger than 30 concurrent turns, and the simulated model never slows down. The deployed
service is different in exactly the ways that matter: Cloud Run admits **10** concurrent
requests to the one instance and queues the rest, and the real model has a rate limit. The
same burst on Cloud Run would hold 20 turns in Cloud Run's queue (≈ +5–10 s each) and,
priced, cost **779 × $0.022 ≈ $17 in three minutes**. So the overload limit we must add is not
throughput but **admission and spend**: the per-user turn limit and the spend limit in §6.
Our code itself has no limit that returns a clear "try later" today; that is a finding, not a
pass.

### 2.4 Deployed run (Dec 3)

Run on Dec 3 against prod (`baskd-agent-00010-q8p`, Cloud SQL state, Google sign-in on, real
model `claude-opus-5-5`, real Google Calendar, Dropbox and Trello). Since Level 4.1, operator
keys no longer act for a shared account, so the run used one **personal access token** (scopes
`chat` and `approve`, one day, revoked right after) of a teammate's own account. All virtual
users act as that one person, so every approved task wrote into that person's own calendar,
Dropbox and Trello. `--slots-from` gives each task its own title (`Load test #N`) and free
half-hour; a fixed request would hit the approval's duplicate check after the first task.
Output: [`readiness/deployed-3users-5min.txt`](readiness/deployed-3users-5min.txt) /
[`.json`](readiness/deployed-3users-5min.json).

```bash
PREPD_AGENT_URL=https://baskd-agent-2h3zmmmvma-ue.a.run.app \
  uv run prepd token create --name load-test --days 1 --scope chat --scope approve
# save it as "<name><TAB><token>" in a file outside the repo, then:
uv run python scripts/load_prepd.py run --url https://baskd-agent-2h3zmmmvma-ue.a.run.app \
  --keys <file> --users 3 --duration 300 --task-interval 100 --poll-interval 5 \
  --approval-wait 10 --ramp 30 --slots-from 2026-12-14 --out docs/readiness/deployed-3users-5min
uv run prepd token revoke <token id>   # and delete the "Load test #N" events, agendas and cards
```

| Measure | Result | Objective | Met? |
| --- | --- | --- | --- |
| Requests | 186 in 300 s; **0 errors, 0 timeouts, 0 rate-limited** | < 1% | yes |
| Tasks | **9 started, 9 correct** (executed, outcome ok, event id returned) | 100% | yes |
| Time to first reply (n = 9) | p50 7.1 s, **p95 9.1 s** | p95 ≤ 15 s | yes |
| Task completion excl. review (n = 9) | p50 10.2 s, **p95 12.1 s** | p95 ≤ 45 s | yes |
| Approval execution (n = 9) | p50 2.5 s, **p95 2.9 s** (Calendar check + create, Dropbox, Trello) | p95 ≤ 10 s | yes |
| Ordinary reads (n = 168) | p50 46 ms, **p95 120 ms**, p99 167 ms | p95 ≤ 300 ms, p99 ≤ 1 s | yes |

**Reading it.** Deployed, a turn costs about 2 s more than the local scripted run (real model
spread, Cloud SQL, the API hop) and an approval about 2.5 s (real providers), well inside the
objectives. Reads stay fast while turns run. Limits: 9 tasks is a tiny sample (p95 and p99 are
the slowest task); concurrency never passed 1 turn and 3 tasks, so this says nothing about the
10-request limit, which §2.3 and §3 cover by reasoning only. Model spend was about $0.20.
The 2-user run during the rollback drill (§4.2) adds 6 more tasks, all correct.

## 3. Capacity across the request path

Following the handout's worked example, for the promised workload: **10 users, one task each
per 100 s = 6 tasks/min = 0.1 tasks/s**. Per-task figures come from the real-model eval
([after-prep-field.json](product/eval/after-prep-field.json), 35 runs, `claude-opus-5-5`,
effort medium) and from reading the code path.

**One task, traced** (CLI → agent → model / API → providers → database):

| Stage | Per task | Source |
| --- | --- | --- |
| Agent HTTP requests | 1 create + 1 message + 1 approve + 2 shows = 5, plus polling (§1.1) | `clients/prepd/src/prepd/cli.py` |
| Model calls | 1.86 mean (2 for a supported request; 1 for a clarifying question) | eval |
| Model tokens | 3,516 input + 399 output (mean); max 3,959 + 540 | eval |
| Model cost | $0.022 mean (Opus 5.5: $4 / $20 per MTok), $0.027 max | eval |
| Google Calendar | 3: the `list_events` tool, approval's duplicate check (`list`), `create` | `agent/loop.py`, `agent/approvals.py`, `workflow/meeting_prep.py` |
| Dropbox (Team 3 package) | 1 `create` (+1 `get_metadata` on a resume) | `workflow/meeting_prep.py` |
| Trello (Team 4 package) | 2: `list_issues` (duplicate tag) + `create_issue` | `workflow/meeting_prep.py` |
| Database | ≈ 15 statements, one connection, serialised by a process lock | `agent/store.py` |
| Storage | ≈ 15 KB per task (history with raw model blocks, proposal, run record) | `agent/store.py` |

**Demand vs limits at 6 tasks/min:**

| Resource | Demand | Limit | Headroom / verdict |
| --- | --- | --- | --- |
| Model calls | 6 × 1.86 ≈ **11 calls/min** | Our Anthropic organisation's tier limits (RPM, input and output TPM) — **not checked**; proposed owner Sam reads them from the Console | Unknown until checked. Tokens: 6 × 3,516 ≈ **21 k input tokens/min**, 2.4 k output/min |
| Model spend | 6 × $0.022 = **$0.13/min ≈ $7.9 per busy hour** | Proposed launch-week budget **$50** (Console spend limit; owner Sam) | A realistic week (≈ 40 users × 5 tasks/day × 5 days = 1,000 tasks) ≈ **$22**; the budget covers ≈ 2,200 tasks |
| Google Calendar | 6 × 3 = **18 calls/min** (one service account = one quota "user") | 600/min per user per project; 10,000/min per project ([Calendar API quota](https://developers.google.com/workspace/calendar/api/guides/quota)) | 3% of the per-user limit. Scales |
| Dropbox | ≈ **6 calls/min**, one linked account shared by all users | Not published; per linked user; `429 too_many_requests` with `Retry-After` ([Dropbox performance guide](https://docs.dropboxapi.com/dropbox-api/docs/performance)) | Expected fine; a 429 surfaces as a failed `save_agenda` step, resumable without duplicates |
| Trello | 6 × 2 = **12 calls/min ≈ 2 per 10 s** | 100 requests / 10 s per token, 300 / 10 s per API key ([Trello rate limits](https://developer.atlassian.com/cloud/trello/guides/rest-api/rate-limits/)) | 2%. `list_issues` grows with the board (it pages); watch it |
| Agent turns in flight | Little's law: 0.1 tasks/s × ≈ 5 s per turn = **0.5 on average** | Cloud Run: 1 instance × concurrency 10 | Fine on average; the burst (30 turns at once) queues 20 behind the 10 slots, ≈ +10–15 s for the last |
| Tasks in flight (incl. 10 s review) | 0.1 × ≈ 16 s ≈ **1.6** | No limit of its own (state is in the DB) | Fine |
| Polling | 10 users / 2 s = **5 reads/s** (30 users: 15/s) | Each read is a few ms and holds a concurrency slot briefly | Fine; the reason reads stay in their own SLO |
| Database connections | **1 per instance** (the store holds one connection) | db-f1-micro: 25 | Fine; alert at 10 (§4.3) |
| DB throughput | ≈ 6 × 15 / 60 + 5 reads/s ≈ **6–7 statements/s**, serialised | One connection; a Cloud SQL round trip through the connector is a few ms | Fine for 10 users; the single lock is the first thing to change for 10x |
| Storage | 1,000 tasks × 15 KB ≈ **15 MB** | 10 GB disk | Fine |

**What scales, what needs coordination, what needs limiting.**

- *Scales now:* the provider quotas (Google, Trello) and the database at this size.
- *Cannot scale by adding instances:* the agent is pinned to **max 1 instance** because
  approvals take an in-process lock as well as the database compare-and-set (`infra/agent.tf`).
  Its ceiling is 10 concurrent requests. Turns are long (≈ 5 s), so ≈ 2 turns/s is the
  theoretical ceiling, far above 0.1/s.
- *Needs advance coordination:* the model allowance and spend (shared org key; Sam), and the
  shared Dropbox/Trello/Google accounts other teams also use (a burst from us is their burst).
- *Tightest constraint:* **model spend and allowance**, then the 10-slot concurrency of the
  single instance during bursts. More instances do not help the first.
- *What happens at the limit today:* on the measured release candidate, nothing in the app
  limits a user (Levels 4.1 and 4.2 add per-account limits; see §6). Cloud Run queues
  requests beyond 10 and answers `429` when it cannot place them; the model API's own `429`
  becomes our `503 model_unavailable` (retryable). **Needs fixing:** a per-user limit on agent
  turns (proposed: 10 turns per user per 10 minutes, `429 rate_limited` with `Retry-After`),
  proposed owner Karthik.

**Admission plan (start small, expand on evidence).**

| Stage | Who | Max simultaneous | Advance when | Pause / roll back when |
| --- | --- | --- | --- | --- |
| 0 (now) | Team 7 | 5 | #95 applied (state in Cloud SQL), alerts applied with a real inbox, spend limit set | — |
| 1 | + Teams 2 and 5 (keys by hand) | 10 | 24 h at stage 1 with < 1% 5xx, no stuck `executing`, turn p95 ≤ 15 s (Cloud Run latency panel), deployed run (§2.4) passed | Any SLO in §1.2 missed for 30 min, a stuck proposal, or spend > $10/day: stop issuing keys, flip `DISABLE_AGENT` if needed |
| 2 | + the class (keys on request) | 30 (burst tested) | Stage 1 criteria for 48 h and the per-user limit shipped | Same |

## 4. Operational controls

### 4.1 Kill switches (exist today)

Both are read at startup (`src/baskd/agent/app.py`, `AgentSettings`), so flipping one deploys a
new revision (≈ 1–2 min; the startup probe allows 2). Reads keep working throughout.

| Switch | Effect | Users see | Tests |
| --- | --- | --- | --- |
| `BASKD_AGENT_DISABLE_AGENT=true` | No new model turns. Reads, approvals of pending proposals, rejects and cancels still work | `503 agent_disabled` "paused by an operator" (retryable) on messages | `test_no_model_and_disabled_agent_are_503`; rehearsal §5 |
| `BASKD_AGENT_DISABLE_WRITES=true` | Approvals refused, nothing written to any provider; proposals stay `pending` and can be approved later | `503 writes_disabled` on approve | `test_writes_switch_blocks_approval_and_keeps_the_proposal`; rehearsal §5 |

```bash
# Stop new agent work (keep reads and approvals):
gcloud run services update baskd-agent --project baskd-calendar --region us-east1 \
  --update-env-vars BASKD_AGENT_DISABLE_AGENT=true
# Stop all provider writes (keep reads and new proposals):
gcloud run services update baskd-agent --project baskd-calendar --region us-east1 \
  --update-env-vars BASKD_AGENT_DISABLE_WRITES=true
# Turn both off again:
gcloud run services update baskd-agent --project baskd-calendar --region us-east1 \
  --remove-env-vars BASKD_AGENT_DISABLE_AGENT,BASKD_AGENT_DISABLE_WRITES
# Check which revision serves and its switches:
gcloud run services describe baskd-agent --project baskd-calendar --region us-east1 \
  --format='yaml(status.traffic,spec.template.spec.containers[0].env)'
```

**Caveat (needs fixing):** the switches are not Terraform variables, so the next
`terraform apply` removes them silently. Whoever applies during an incident must check first.
Proposed: `agent_disable_agent` / `agent_disable_writes` variables in `infra/agent.tf` (owner
Bryant). The whole agent can also be taken offline by removing `allUsers` invoker
(`gcloud run services remove-iam-policy-binding baskd-agent --region us-east1 --member=allUsers --role=roles/run.invoker`);
that also stops reads, so prefer the switches. The S3 fixed workflow (`prepd prep`) keeps
working with the agent off.

### 4.2 Rollback (previous image digest)

The agent is deployed by Terraform (`agent_image`, pinned by digest), not by `deploy.yml`
(which ships the API service `baskd` and already rolls back automatically, `docs/DEPLOYMENT.md`
§6). Rolling back the agent is a traffic switch to the previous revision, which keeps its own
digest and configuration:

```bash
gcloud run revisions list --service baskd-agent --project baskd-calendar --region us-east1  # newest first
gcloud run services update-traffic baskd-agent --project baskd-calendar --region us-east1 \
  --to-revisions <previous-revision>=100
curl -fsS https://baskd-agent-2h3zmmmvma-ue.a.run.app/health        # {"status":"ok","model_configured":true}
uv run prepd ask "what is on my calendar tomorrow"                   # one real journey with a team key
# Make it stick: Terraform would move traffic back to the newest revision on the next apply.
gcloud run revisions describe <previous-revision> --project baskd-calendar --region us-east1 \
  --format='value(spec.containers[0].image)'      # put this digest in agent_image (prod.tfvars)
```

What a rollback cannot undo: events, agenda files and cards an approved run created (they stay;
`docs/DEPLOYMENT.md` §6), and database state. The store has no migrations (`CREATE TABLE IF NOT
EXISTS`), so a schema change must stay readable by the previous version. **Special case:**
rolling back from a Cloud SQL revision (#95) to a SQLite one (v0.4.0) hides every pending
proposal in Cloud SQL; roll back to a revision that still has `BASKD_AGENT_DATABASE_URL`.
**Warm the target first.** The agent allows one instance per revision and scales to zero, so the
previous revision is usually cold. Moving traffic to a cold revision makes Cloud Run answer
`429` (no instance available) until it starts. Before `update-traffic`, give it a tag and wake it:

```bash
gcloud run services update-traffic baskd-agent --project baskd-calendar --region us-east1 \
  --set-tags warm=<previous-revision>
curl -fsS https://warm---baskd-agent-2h3zmmmvma-ue.a.run.app/health
# now update-traffic as above, then: --remove-tags warm
```

**Drill, Dec 3** (with the 2-user load of §2.4 running throughout,
[`readiness/deployed-rollback-drill-2users.txt`](readiness/deployed-rollback-drill-2users.txt) /
[`.json`](readiness/deployed-rollback-drill-2users.json)). The previous revision (`00009`) predates
sign-in and cannot serve with the API in user mode, so the "bad release" was a harmless new
revision: the same image plus one marker variable.

| Step (UTC) | What | Effect on the load |
| --- | --- | --- |
| 15:43:04–15:43:49 | Release: `gcloud run services update --update-env-vars BASKD_AGENT_RELEASE_DRILL=dec3` → `00011`, 100% after its probe passed | none: no errors, no stall |
| 15:43:54–15:44:02 | **Rollback**: `update-traffic --to-revisions baskd-agent-00010-q8p=100` (8 s). `00010` was cold | **3 requests answered 429** (2 load reads, 1 health check), one read waited 21 s; first instance up at 15:44:00, `200` in 80–190 ms from 15:44:29 |
| 15:48:17 | Back to a clean state: `--remove-env-vars` with `--no-traffic --tag restore` → `00013` (same configuration as `00010`), woken through its tag | — |
| 15:48 | `update-traffic --to-latest --remove-tags restore` on the **warm** revision, probing `/health` every second | **25 of 25 probes `200`** |

Load result across the drill: 251 requests, 0 errors, 0 timeouts, 2 rate-limited (the 429s
above), **6 of 6 tasks correct**. Recovery took 8 s of `gcloud` plus about 30 s of cold start.
Warming first removed the errors. Afterwards the agent serves `LATEST` (`00013`). A targeted
`terraform plan` shows only the revision name, which gcloud set and the next apply clears. Rollback
drill: **done Dec 3**.

### 4.3 Alerts and dashboard (Terraform, tested offline, not applied)

[`infra/agent_observability.tf`](../infra/agent_observability.tf) adds, when the agent exists:

- **Dashboard "Prepd agent"**: answers per minute by 2xx/4xx/5xx, latency p95, concurrent
  requests vs the limit of 10, instance count, CPU, and Cloud SQL connections vs 25, with a link
  back to this runbook.
- **Alert: more than 5% of the agent's answers are 5xx over 5 minutes** (a user-visible failure:
  model down, calendar check failing, a bug). It pages `alert_emails` and its documentation
  names the first action. A kill switch also answers 503, so expect it then.
- **Alert: database connections above 10 of 25 for 5 minutes.**
- Offline tests: `agent_alerts_and_dashboard_exist_only_with_the_agent` and
  `agent_error_alert_pages_on_user_visible_5xx` in `infra/tests/plan.tftest.hcl`
  (`cd infra && terraform init -backend=false && terraform test`: 21 passed).

Gaps (**not done**): applying it and proving the alert reaches an inbox and clears (the API's
burn-rate alert was tested that way, `docs/SLO.md` "Tested end to end"; owner **Bryant**);
per-operation latency for the agent in Cloud Monitoring (Cloud Run's latency metric mixes 3 ms
reads with 5 s turns; a request log line like the API's, `api/request_log.py`, would split
them; owner **Karthik**); a model-spend signal (today only the Anthropic Console; owner **Sam**).
Fallback if Monitoring is down: `gcloud run services logs read baskd-agent --region us-east1
--limit 100`, the `runs` table (§4.4) and the team channel.

### 4.4 Incident runbook: the agent

First, always: note the time, post in the team channel, and check the dashboard's 5xx panel and
`gcloud run services logs read baskd-agent --project baskd-calendar --region us-east1 --limit 100`.

| Incident | How it shows | Users can still | First action | Recovery and what to tell users |
| --- | --- | --- | --- | --- |
| **Model outage or rate limit** | 5xx alert; messages answer `503 model_unavailable` (retryable) | Read, approve, reject and cancel existing proposals; use the fixed workflow `prepd prep` | Check https://status.anthropic.com and the Console's rate-limit page. If it is our limit, flip `DISABLE_AGENT` so users get a clear "paused" instead of failures | Nothing to repair: no turn is stored when the model fails. Tell users "ask again when we post that it is back". Rehearsed §5 |
| **Provider outage** (Google, Dropbox, Trello, or our API) | Approvals fail: `calendar_check_failed` (nothing written, proposal stays pending) or a run `failed` at a step with `failed_step` and what already exists | Everything except executing approvals | Flip `DISABLE_WRITES` so approvals wait instead of half-running. Check the API's dashboard (`docs/OPERATIONS.md` §6) to see which provider | Turn writes back on. Failed runs resume without duplicates: the user asks "retry" and the agent proposes again with the `event_id` it was told. Rehearsed §5 |
| **Stuck `executing` proposal** (the instance died mid-approval) | A proposal stays `executing`; approve and reject both answer `409 proposal_not_pending` | Everything else | Find it, then check the calendar, the agenda path and Trello for what it created (the payload has the title and time) | Mark it failed and uncertain (below); the user sees "result unknown, check your calendar" and can retry safely (approval refuses a second event with the same title and time). The SQL is tested: `tests/unit/test_readiness_runbook.py` |
| **Cost spike** | Anthropic Console usage or spend-limit email; no in-app signal yet | — | Flip `DISABLE_AGENT`. Find the heavy users (below). Revoke a key by removing its hash from `agent_keys` and applying, or `gcloud run services update ... --update-env-vars` with the shorter `BASKD_AGENT_KEYS` | Turn the agent back on. Tell the user whose key was revoked why |
| **Bad release** | Errors or wrong behaviour starting at a deploy (dashboard's 5xx panel; the revision in `gcloud run services describe`) | Depends | Roll back (§4.2) | Verify `/health` and one journey; pin the previous digest in Terraform; open `Release vX.Y.Z: <problem>` (AGENTS.md §5) saying which proposals ran on the bad version |

Database access for the queries below:
`gcloud sql connect baskd-agent --project baskd-calendar --user prepd --database prepd` (the
password is in the `baskd-agent-database-url` secret; never paste it in the channel).

```sql
-- Stuck runs older than 5 minutes (a healthy approval finishes in seconds):
SELECT id, user_id, conversation_id, updated_at FROM proposals
WHERE status = 'executing' AND updated_at < to_char(now() - interval '5 minutes', 'YYYY-MM-DD"T"HH24:MI:SS');
-- Release one, as failed and uncertain (the app shows "result unknown, check your calendar"):
UPDATE proposals SET status = 'failed', updated_at = to_char(now(), 'YYYY-MM-DD"T"HH24:MI:SS"+00:00"'),
  outcome = '{"ok": false, "uncertain": true, "steps": [], "links": {}, "error": {"code": "agent_restarted", "message": "The service restarted while this ran; check the calendar before retrying.", "failed_step": null, "retryable": true}}'
WHERE id = '<proposal id>' AND status = 'executing';
-- Who is using the model, last hour (cost spike):
SELECT user_id, COUNT(*) AS turns, SUM((record::json->>'input_tokens')::int) AS input_tokens,
  SUM((record::json->>'output_tokens')::int) AS output_tokens FROM runs
WHERE created_at > to_char(now() - interval '1 hour', 'YYYY-MM-DD"T"HH24:MI:SS')
GROUP BY user_id ORDER BY input_tokens DESC;
```

(`updated_at` and `created_at` are ISO-8601 UTC text, so string comparison orders them.)

**Cloud SQL restore (to rehearse: owner Bryant).** Backups are daily at 08:00 UTC
(`infra/agent.tf`), with no point-in-time recovery, so the worst case loses up to 24 h of
conversations and pending proposals (executed work stays in the providers). Restore into a
disposable instance, never over prod:

```bash
gcloud sql backups list --instance baskd-agent --project baskd-calendar
gcloud sql instances create baskd-agent-restore-drill --project baskd-calendar --region us-east1 \
  --database-version POSTGRES_16 --edition ENTERPRISE --tier db-f1-micro
gcloud sql backups restore <backup-id> --project baskd-calendar \
  --backup-instance baskd-agent --restore-instance baskd-agent-restore-drill
# verify: connect to the drill instance and compare with prod
#   SELECT status, COUNT(*) FROM proposals GROUP BY status;   SELECT COUNT(*) FROM runs;
gcloud sql instances delete baskd-agent-restore-drill --project baskd-calendar
```

Record the time it took (RTO) and the row counts against prod here when it is done.

## 5. Rehearsals

### 5.1 Run locally under load (2026-12-02)

Each: 6 users, 160 s, one task per user every 30 s, a read every 3 s, 10 s review (20 s for
the restart), model calls 2.0–3.0 s; the fault at 40 s, the recovery at 80 s. Command:
`uv run python scripts/rehearse_prepd.py <scenario> --users 6 --duration 160 --task-interval 30 --approval-wait 10 --out docs/readiness/rehearsal-<scenario>`.
Each output (`docs/readiness/rehearsal-*.txt` / `.json`) has the injection times, a 10-second
timeline and the proposals' statuses at the end. These ran while the 15-minute baseline ran on
other ports of the same machine.

| Rehearsal | Expected | Observed | Verdict / fix |
| --- | --- | --- | --- |
| **Model unavailable** 40–80 s ([txt](readiness/rehearsal-model_outage.txt)) | New turns get `503 model_unavailable` (retryable); reads and approvals of existing proposals keep working; recovery without a restart | 7 tasks failed at the message step (14 answers: each user's one retry also failed); **all 305 reads and 29 approvals succeeded**, including approvals of proposals made before the outage; turns succeeded again right after 80 s; 29 `executed`, none pending | As designed. The user is told to retry; nothing is stored for a failed turn |
| **API down** 40–80 s ([txt](readiness/rehearsal-api_down.txt)) | Approvals refused with nothing written (`calendar_check_failed`); proposals stay `pending` and can be approved after recovery | **10 approvals answered `503 calendar_check_failed`; those 10 proposals stayed `pending`** (none `executing` or half-done); after 80 s new approvals executed. Turns kept answering: the `list_events` tool failed and the scripted model proposed anyway | As designed for approvals. *Finding:* the real model, told the calendar read failed, may still propose a time without checking conflicts; the eval has no case for it (owner Arda: add an eval case) |
| **Provider failure mid-approval** (storage failing) 40–80 s ([txt](readiness/rehearsal-provider_failure.txt)) | Run recorded `failed` at `save_agenda` with the created event kept; nothing stuck; resume does not duplicate | **10 approvals returned `200` with status `failed`** (the run, not the request, failed); 0 stuck, 0 unexpected errors; 26 executed otherwise. Outcome shape (failed step, event kept, resume without duplicates) is asserted by `test_failed_step_keeps_completed_steps_and_tells_the_model` | As designed. Note for operators: these failures are **invisible to the 5xx alert** (the approval answer is 200); see §4.3 gap on per-operation telemetry |
| **Restart while pending** (SIGKILL at 45 s, back at 47 s) ([txt](readiness/rehearsal-restart_pending.txt)) | Pending proposals survive in the database and can be approved after the restart | **36 of 36 tasks correct**, including every task whose 20 s review spanned the kill; the only errors were 4 reads that hit the 2 s gap (`ConnectError`); 36 `executed`, none stuck | As designed with SQLite; on Cloud SQL after #95 the same holds (`tests/unit/test_agent_store.py` runs the contract on both). The kill did not land inside an approval, so the stuck-`executing` case was rehearsed separately (§5.2) |
| **Kill switch during load**: `DISABLE_AGENT` at 40 s, `DISABLE_WRITES` at 80 s, neither at 120 s ([txt](readiness/rehearsal-kill_switch.txt)) | Disabled agent: messages `503 agent_disabled`, reads and approvals work. Disabled writes: approvals `503 writes_disabled`, proposals stay pending. Off: normal | **12 `agent_disabled`** (6 tasks), **6 `writes_disabled` with those 6 proposals left `pending`**; reads and approvals worked while the agent was off; normal again after 120 s. 30 `ConnectError`s came from our local restart gaps (≈ 2 s each) | Switches work as designed. Locally a flip is a process restart; on Cloud Run it is a new revision with traffic moved after the probe passes, so no gap is expected. **Checked Dec 3 in the rollback drill (§4.2): a new revision took traffic with no errors; moving traffic to a cold revision did not (3 × 429) until it was warmed first** |

### 5.2 Run as tests

- **Stuck `executing` proposal** (the process dies between the compare-and-set and `finish`):
  `tests/unit/test_readiness_runbook.py` reproduces it, shows that approve and reject both
  refuse it (`409 proposal_not_pending`), and runs the runbook's find and release statements
  (§4.4), after which the user sees "failed, uncertain". *Finding:* nothing releases such a
  proposal automatically; the runbook is the fix for launch, and a sweep at startup is a
  follow-up (owner Karthik).
- Existing tests that cover the rest of the failure map (DESIGN.md "P4"): model limits and
  timeouts, the uncertain timeout after a write and the no-duplicate retry
  (`test_timeout_after_the_write_is_uncertain_and_retry_makes_no_second_event`), token failure,
  isolation between users, cancel. All pass in `make check`.

### 5.3 Need prod

| Rehearsal | Procedure | Proposed owner |
| --- | --- | --- |
| Agent rollback drill (and whether a switch flip drops requests) | **Done Dec 3** (§4.2): no errors on release, 3 × 429 rolling back to a cold revision, none once warmed | — |
| Cloud SQL backup restore into a disposable instance | §4.4 | Bryant |
| Alert reaches the inbox and clears | apply §4.3; flip `DISABLE_AGENT` and send 20 messages (each answers 503), confirm the email, flip back, confirm it closes | Bryant |
| Game day by someone who did not write this runbook | pick two of §5.1, inject in a local or staging stack, they recover using only this document | Dan |

## 6. Launch decision

**Decision (proposed, for the team to confirm): ready with restrictions for stage 0–1**
(Team 7, then Teams 2 and 5, at most 10 simultaneous users, keys issued by hand), **once the
three blocking items below are done. Not ready for the whole class** until the stage-2 items
are done. No access-control or data-loss blocker was found in the code: approval is bound to
the exact payload, users are isolated (`TestApprovalBoundary`), and pending work survives
restarts once #95 is applied.

| Item | Status | User impact if it goes wrong | Mitigation | Proposed owner | Follow-up |
| --- | --- | --- | --- | --- | --- |
| Agent state in Cloud SQL (#95) applied to prod | **Done** Dec 3: a pending proposal survived revisions 00007 → 00010 | A new instance loses every pending proposal | `agent_database = true` (infra/README.md "Agent database") | Bryant | done |
| Agent alerts applied with a real inbox, and a test page received and cleared | **Blocks stage 1**: the two alert policies and the dashboard were applied Dec 3; a test page has not been received yet | Failures go unnoticed | `infra/agent_observability.tf` (tested offline) | Bryant | Dec 3 |
| Model spend limit and rate-limit tier checked | **Blocks stage 1** | Surprise bill; model 429s at a burst | Console spend limit $50 for the week; record the tier in §3 | Sam | Dec 3 |
| Promised workload, local | Ready | — | §2.2 | Arda | done |
| Overload (3x burst), local | Ready locally (§2.3); no app-level admission limit | Deployed: queueing beyond 10 slots, and spend | Per-user limit and spend limit (rows below) | Arda | done |
| Model outage, API down, provider failure, restart, kill switch | Ready (rehearsed locally) | §5 | Runbook §4.4 | Arda | done |
| Deployed load run (small) | **Done** Dec 3 (§2.4): 9 + 6 tasks correct, first reply p95 9.1 s, approval p95 2.9 s | Unknown Cloud Run/Cloud SQL latency | §2.4 command | Arda | done |
| Per-user limit on agent turns | Deployed Dec 3 with Levels 4.1 and 4.2: 20 model-calling messages per account per minute, and a daily token budget per account ([DESIGN.md P11](../DESIGN.md#p11-level-5-launch-readiness)); not yet measured under load | One user can spend the budget or fill the 10 slots | `429 rate_limited` with `Retry-After`, `429 token_budget_exceeded`; keys stay revocable | Karthik | Dec 4 |
| Stuck `executing` released automatically (startup sweep) | Needs fixing | A proposal killed mid-run stays stuck until an operator runs §4.4 | Runbook SQL (tested) | Karthik | Dec 5 |
| Eval case: calendar read fails, model still proposes | Needs doing | A proposal that ignores existing meetings | Approval's duplicate check still runs | Arda | Dec 4 |
| Kill switches as Terraform variables | Needs fixing | An apply silently re-enables a switched-off agent | Check before applying (§4.1) | Bryant | Dec 4 |
| Per-operation agent latency and run outcomes in Monitoring | Needs fixing | Turn latency hidden among fast reads; failed runs answer 200 and never page (§5.1) | Load-test numbers until then | Karthik | Dec 5 |
| Rollback drill on the agent | **Done** Dec 3 (§4.2); warm the target revision first | Slow recovery from a bad release | §4.2 procedure | Arda | done |
| Cloud SQL restore drill | To rehearse | Unknown RTO; up to 24 h of agent state lost | §4.4 procedure; consider point-in-time recovery | Bryant | Dec 4 |
| Game day with a teammate who did not write this runbook | To rehearse | Runbook gaps found during a real incident | Rerun §5 scenarios with them driving | Dan | Dec 5 |
| Launch-week coverage | Proposed | No one answers | Arda (Mon–Tue), Sam (Wed), Karthik (Thu), Dan (Fri); escalation: Bryant (infra); users report in the course Slack thread / GitHub issues | team | Dec 2 |

**Thresholds for acting during launch week** (who: the on-call above):

- *Expand* a stage only when its "advance when" row in §3 holds.
- *Stop issuing keys* when turn p95 > 15 s for 30 min, 5xx > 1% over an hour, or spend > $10/day.
- *Disable the agent* (`DISABLE_AGENT`) when the 5xx alert fires and the cause is the model or
  cost; *disable writes* when a provider is failing mid-run.
- *Roll back* when errors start at a deploy.

This decision applies to the release candidate above. A material change (new model, prompt or
tool, a schema change, Level 4 auth) needs the affected rows checked again.
