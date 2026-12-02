# Prepd: discovery notes and assumption tests

Companion to the [product brief](BRIEF.md). This file keeps three kinds of statement apart:
- **Observed:** something that happened to our team, checkable in this repository, its pull
  requests or the course's own requirements.
- **Told to us:** what someone outside the team said, in their words. None yet (§2).
- **Assumed:** what we believe but have not tested. Listed in §3 and in the brief's §7.

## 1. Our own team's experience (observed)

| What happened | Where to check |
| --- | --- |
| In HW2, Teams 2, 5 and 7 had to agree on one Calendar API contract by October 28. Team 7 coordinated. The agreement ran over an email thread, a shared memo (four versions), a Slack channel and, after that, pull requests in the shared package repository | `DESIGN.md` §6 (the joint email thread and `#calendar`), `CHANGELOG.md` 0.2.0 (the joint contract's rules), the shared repository `Airbus-A330/OSPSD-Calendar` |
| The decisions reached code two weeks after the agreement: two of the changes it required of Team 7 were merged on November 11 | PR #54 (malformed JSON returns `400`) and PR #56 (`403 access_denied`) |
| Every milestone we wrote the same kind of document by hand: who does what by when, and what each meeting must decide | `docs/REVIEW_RELEASE_CHECKLIST.md`, `docs/FINAL_RELEASE_CHECKLIST.md` |
| In HW3 Milestone 1, the design review with Team 3 was arranged in a Slack direct message and held on a pull request | `DESIGN.md` H9, PR #73 |
| The weekly team update (due before each Wednesday class) is a recurring meeting-prep chore. We missed it several times in November | The course's team-updates document |

**What we take from it.** For a small team, preparing a meeting means three chores in three
tools: a calendar entry, an agenda, and someone owning the follow-up. Nothing links the three,
and the chore belongs to nobody, so it slips.

**What it does not show.** That anyone outside Team 7 has this problem, or that they would let
an agent do the chores. Those are assumptions until §2 has real answers.

## 2. Conversations with people outside the team

The handout makes these optional. We plan three during launch week (December 2–6), one per
teammate listed below. Write down what the person said in their own words. Do not pitch Prepd.

| Who (role, not name) | Date | How they do it today | What slows them down | Quote (their words) | Link to notes |
| --- | --- | --- | --- | --- | --- |
| TODO(Sam): a team lead from another course team | | | | | |
| TODO(Karthik): someone who ran a cross-team meeting this semester | | | | | |
| TODO(Bryant or Dan): a club or project coordinator outside the course | | | | | |

**Interview guide** (about 10 minutes):
1. Tell me about the last meeting you organised. What did you do before it started?
2. Where did each part live: the invite, the agenda, the follow-up tasks?
3. What did you skip or do late, and what happened because of it?
4. Have you tried anything to make this easier? What happened to it?
5. If someone else prepared the meeting for you, what would you still want to check yourself?

Question 5 is the one that tests assumption 1 below. Listen for whether they want to review
before anything is created.

## 3. Assumption tests

### Technical: retrying a meeting prep does not duplicate anything

- **What we believe.** Retrying a prep after a failure or a timeout does not create a second
  event, agenda or issue.
- **Why the plan depends on it.** Prepd executes an approved proposal across three providers.
  If a step fails, the user must be able to finish the run safely. If a retry could duplicate
  records, every failure would need manual cleanup, and an approval would no longer mean "this
  happens once".
- **What would change our mind.** A resumed run that creates a second record in any provider.
- **The test** (Milestone 1, `v0.3.0`):
  - The workflow resumes by `event_id` and looks before it writes
    (`src/baskd/workflow/meeting_prep.py`): the event is read, not created; the agenda is
    written to a path derived from the event id, and an existing file means "already saved";
    the issue is looked up by its `[evt:<id>]` tag before one is created.
  - Unit tests with controlled failures, in `tests/unit/test_meeting_prep.py`:
    `test_resuming_a_finished_run_reuses_everything`,
    `test_storage_failure_reports_the_event_and_resume_finishes`,
    `test_uncertain_issue_create_is_not_retryable_and_resume_does_not_duplicate` and
    `test_conflict_on_save_means_already_saved`. Through the API, in
    `tests/unit/test_api_workflows.py`: `test_resuming_with_event_id_creates_nothing_new` and
    `test_resume_after_the_failure_reuses_the_event_and_agenda`.
  - On the deployed service, against the real Google Calendar and Team 3's Dropbox (issue
    #68, November 20): a run with a controlled failing issue tracker returned `503`,
    `failed_step: create_issue`, `retryable: false`, with the event and agenda listed in
    `completed`. Resending the same body with `event_id`, after restoring Team 4's Trello,
    reused the event and agenda and created only the issue. Each record was checked in its
    provider.
- **What we observed.** No duplicate in any of these runs. One limit: an issue whose create
  timed out is found only among the newest 100 issues (`DESIGN.md` H4, Decision 3).
- **The decision it led to.**
  - A proposal is bound to its approval. The agent service executes the stored payload of the
    approved proposal, not a new model output.
  - Execution reuses the Milestone 1 resume path. When an approved run fails partway, the
    agent service tells the model which steps finished and the `event_id`; a retry is a **new
    proposal** with that `event_id`, which the user approves again (a changed proposal needs
    new approval). The workflow then skips the steps that already exist.
  - When the outcome is unknown (a timeout after the request was sent), the user is told to
    check their calendar first, and approval reconciles before creating: it refuses a second
    event with the same title and time (`event_exists`). Found in review by Bryant on PR #78.
- **What we keep, change or investigate.** Keep resume-by-id and the reconcile check.
  Investigate an idempotency key per proposal, which the API would need to support, so a run
  that times out is safe to repeat without relying on the title-and-time match.

### Product: users want to approve a change set, not have the agent write directly

- **What we believe.** A coordinator prefers to see the event, agenda and issue before they
  exist, and to approve them, over an agent that creates them straight away.
- **Why the plan depends on it.** The whole of S1 is built around one approval. If users want
  speed over control, Prepd should write first and offer undo instead.
- **What would change our mind.** In launch week, most proposals approved unchanged, and
  users saying the approval step is in the way. Or the opposite: most proposals edited or
  rejected, which would say the agent's drafts are not good enough to approve.
- **The test.** In launch week we count proposals approved unchanged, approved after an
  edit (a new proposal replacing an earlier one), and rejected. We also ask interview
  question 5 (§2).
- **What we observed.** Nothing yet. **This assumption is untested.** Results go here after
  launch week.
