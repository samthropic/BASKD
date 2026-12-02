# Prepd: product brief

| | |
| --- | --- |
| **Team** | Team 7 (BASK'D), Calendar vertical |
| **Members** | Arda, Bryant, Dan, Karthik, Sam |
| **Product** | Prepd, a meeting-prep agent built on BASK'D |
| **Status** | Milestone 2 (MVP), 2026-12-02. Revised as launch week teaches us more |
| **Tracker** | GitHub Project: (https://github.com/users/samthropic/projects/2) |
| **Related** | [Discovery notes and assumption tests](DISCOVERY.md) · [Design](../../DESIGN.md#hw3-milestone-2-prepd) |

**Format.** A one-pager in the style of a product requirements document. We picked it because
Prepd has several interacting rules (approval, limits, three providers), and a PRD states them
explicitly in one place a reviewer can check against the code.

## 1. Problem

On October 27 and 28, Team 7 coordinated one decision with Teams 2 and 5: the shared Calendar
API contract for HW2. Getting there took an email thread, a shared memo that went through four
versions, a Slack channel, and then GitHub issues to change our own code. All three teams
agreed on October 28. Two of the code changes that agreement required of Team 7 (malformed
JSON returns `400`, a provider denial returns `403`) were merged on November 11, in PRs #54 and
#56.

Each meeting in that process needed the same preparation, done by hand: put a time on the
calendar, write down what the meeting must decide, and make sure someone owns the follow-up.
Each piece lived in a different tool. Nothing tied the calendar entry to its agenda, or the
agenda to the work it produced. The person preparing had to remember all of it.

The current way fails because meeting prep is three small chores in three tools, and nobody's
job. It gets skipped or done late. Our own weekly team updates, which are a kind of meeting
prep (what shipped, blockers, next steps), were missed several times in November.

## 2. User

**The person who coordinates a recurring team or cross-team meeting in a small project team.**
Examples: a student team lead who runs the weekly sync, or the team member who coordinates a
meeting between several teams, such as a contract review.

What they share:
- They schedule the meeting themselves, on a calendar they control.
- They are expected to arrive with an agenda.
- Their team tracks work in an issue tracker and keeps documents in shared storage.
- They are comfortable in a terminal and already use GitHub every day.

**Who we are not building for:**
- **Executives with assistants, or teams on enterprise calendars.** They need delegation,
  room booking and other people's free/busy times. Our contracts have none of these.
- **People who want the agent to act without review.** Every write in Prepd waits for
  approval. A user who wants fully automatic scheduling will find that slow.
- **Large organisations.** Prepd has one calendar, one board and one storage account per
  deployment in this version (see Scope).

## 3. Evidence

**What we have:** our own team's experience this semester, written up in
[DISCOVERY.md](DISCOVERY.md) §1 and labelled as observed. It is checkable in this repository
and its pull requests.

**What we do not have yet:** conversations with people outside the team. The handout makes them
optional. The interview guide and three open slots are in [DISCOVERY.md](DISCOVERY.md) §2.
Each teammate fills one slot during launch week, in the interviewee's own words.

**Is this only our team's problem?** We do not know yet. What suggests it is not: every team in
this course runs a weekly sync, writes a weekly update and holds a design review with another
team. That is the course's structure, not evidence that those teams find prep painful. We
treat it as an assumption (§7, assumption 1) until the conversations are done.

## 4. Key scenarios

**S1. Schedule and prep a meeting (uses all three verticals).**
1. The user types: "Schedule a 30-minute sync with Team 5 next Tuesday at 3pm and prep it:
   review the contract mismatches and the release plan."
2. The agent works out the title, start and end times, and an agenda. If the time is
   ambiguous (no day, or no time zone it can infer), it asks one question instead of guessing.
3. The agent proposes **one change set** and shows it in full:
   - create the calendar event (Calendar: ours, Team 7, on Google Calendar);
   - save the agenda as `/baskd/meeting-prep/<event id>.md` (Storage: Team 3's Dropbox
     implementation);
   - create a prep issue titled `Prep: <title> [evt:<event id>]` (Issue tracker: Team 4's
     Trello implementation).
4. Nothing is written yet. The user approves that exact proposal, or rejects it, or asks for
   a change, which produces a new proposal that needs its own approval.
5. On approval, the agent service calls the API service's `POST /workflows/meeting-prep`
   with the stored proposal. It reports each step's outcome and the ids or links of what was
   made.
6. If a step fails, the user sees which step failed and what already exists. Resuming the run
   finishes the remaining steps without creating a second event, agenda or issue.

**S2. Check the week (read-only).** The user asks "What meetings do I have this week?" The
agent lists upcoming events through the API (`GET /events`). Reads need no approval.

**S3. Prep a meeting by hand (Level 2).** The same prep runs as a fixed workflow from the
terminal, without the agent:

```bash
prepd prep --title "Sync with Team 5" --start 2026-12-08T15:00:00-05:00 \
  --end 2026-12-08T15:30:00-05:00 --agenda "1. Contract mismatches 2. Release plan"
```

The CLI shows each step as it finishes, and every documented error with what to do next.

## 5. Scope

**Must (Milestone 2):**
- S1 end to end with approval: no provider write without a stored approval for that exact
  proposal.
- S2.
- S3 from the `prepd` CLI.
- A per-user access key for the agent service. Only its SHA-256 hash is stored. A user sees
  only their own conversations and proposals.
- Proposals, approvals and outcomes kept in the agent service's database.
- Limits on model steps, tool calls and time per request. The agent stops with an explanation
  when it reaches one.
- A scripted model for tests, and a real model provider chosen by configuration.

**Should:**
- Resume a failed, approved run from the CLI without duplicates (the API already supports
  this through `event_id`).
- Ask one clarifying question when the date or time is ambiguous.
- Show the exact agenda text in the proposal, not a summary of it.

**Won't (this version), and why:**
- **Per-user provider connections.** Every user's work goes to one shared developer account
  per vertical: one Google calendar, one Dropbox, one Trello list. Level 4 asks for each
  user's own provider access, and we do not meet that yet. Connecting three providers per user
  is more than the time to Milestone 2 allows. The path is known for Trello: Team 4's
  `v1.1.0` takes per-user keys. Until then, users of Prepd can see each other's prepared
  meetings in those shared accounts, and we say so on the getting-started page.
- **A web interface.** Our users already work in a terminal and on GitHub. One interface done
  properly beats two done badly. A web client can call the same agent service later.
- **Background mode.** The user waits for each proposal. Handing off a task and leaving is the
  extra-credit level; we build the interactive path first.
- **Linking the agenda into the calendar event.** The shared calendar `Event` has no
  description field. The agenda's file name and the issue's tag carry the event id instead.
- **Editing or deleting events through the agent.** The agent has no update or delete tool.
  This keeps a misled model from destroying anything, and prep is about creating.
- **Finding a free time across attendees.** The shared contracts have no free/busy query.
- **A managed database.** The agent service uses SQLite on one instance. Its state lasts
  only as long as that instance's disk. A restart loses pending proposals. Records already
  written to the providers are not affected.

## 6. Success metrics and guardrails

| Scenario | Outcome measured in launch week | Target |
| --- | --- | --- |
| S1 | Share of S1 requests that end in an approved and fully executed change set (all three steps done) | ≥ 50 % |
| S1 | Share of proposals approved, versus edited or rejected | Recorded, no target: it tests assumption 1 |
| S1 | Median time from the request to a proposal on screen | ≤ 20 s |
| S2 | Events listed match the calendar for the window asked about (checked in our evaluation runs) | 5 of 5 runs |
| S3 | A teammate who did not write the CLI completes a prep run from the getting-started page alone | Yes, with where they got stuck recorded |

**Guardrails (must never break):**
- Zero provider writes without a stored approval for that exact proposal.
- Zero duplicate events, agendas or issues after a retry or a resume.
- Zero reads of another user's conversation or proposal.
- Zero credentials in model context or in logs.

A breach of any guardrail stops launch-week expansion until it is fixed.

## 7. Assumptions and risks

Ranked by how much damage a wrong assumption would do.

| # | Assumption or risk | If it is wrong | How we find out |
| --- | --- | --- | --- |
| 1 | Coordinators want to approve a proposed change set rather than have the agent write directly | The product's core loop (propose, approve) is wrong, and the brief changes | Approved vs edited vs rejected proposals in launch week; the conversations in DISCOVERY.md §2 |
| 2 | Sharing one provider account per vertical is acceptable for launch week | Users see each other's meetings, agendas and issues; a privacy problem, not only a requirement gap | Said on the getting-started page; per-user Trello first (Team 4 `v1.1.0`) |
| 3 | The model reads dates and time zones correctly ("next Tuesday at 3pm") | A meeting at the wrong time, approved by a user who did not look closely | The proposal shows exact times with their offset; evaluation cases with relative dates |
| 4 | Team 3's and Team 4's packages keep working through launch week | S1 fails at `save_agenda` or `create_issue` | The workflow reports the failed step; we pin tags and report mismatches with a reproduction |
| 5 | A free or low-cost model tier is enough for launch-week traffic | Requests fail on rate limits | Per-request limits, and model usage recorded per request |
| 6 | Losing pending proposals on a restart is tolerable | A user's unapproved proposal disappears | Restarts are rare on one instance; a managed database is the fix |

## 8. Open questions

Owners are proposals: each owner confirms or swaps, as in `AGENTS.md`.

| Question | Owner | Date |
| --- | --- | --- |
| Which model provider and tier do we run during launch week, and what does a request cost? | Arda | 2026-12-03 |
| Who are the three people outside the team we talk to (DISCOVERY.md §2)? | Each teammate, one each | 2026-12-05 |
| Can we move Trello to per-user keys with Team 4's `v1.1.0` before Milestone 3? | Bryant | 2026-12-06 |
| Should the shared calendar contract gain an event description, so the agenda link can live in the event? (A change for Teams 2, 5 and 7) | Arda | 2026-12-09 |
| Move the agent's database from SQLite to a managed Postgres? | Karthik | 2026-12-09 |
| Is a web client worth building for launch-week users who do not use a terminal? | Sam | 2026-12-06 |
