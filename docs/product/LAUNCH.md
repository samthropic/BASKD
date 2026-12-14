# Prepd: launch week report (HW3 Milestone 3)

Launch week ran December 2–8, 2026. This file holds everything Milestone 3 asks for in one
place: the launch post, the feedback we gave and received, the fixes, the traction report and
the retrospective with one blameless postmortem. Companion to the [product brief](BRIEF.md)
and the [discovery notes](DISCOVERY.md).

| | |
| --- | --- |
| Launch post | NYU Slack `#general`, Samantha, Wednesday Dec 2, 6:37 PM ET. TODO(Arda): paste the Slack permalink |
| Getting started | [README "Install prepd"](../../README.md#install-prepd) and [demo](demo.md) |
| Final release | [`v0.5.1`](https://github.com/samthropic/BASKD/releases/tag/v0.5.1), commit `7e19e5c`. The Milestone 3 fixes are to how the release is published and who can sign in, not to the code |
| Data sources | Cloud Logging for the `baskd-agent` and `baskd` Cloud Run services, Dec 2 23:00 UTC – Dec 8 (every request except `/health` writes one log line); GitHub issues on `samthropic/BASKD` |

## 1. Feedback we gave other teams

Handout §6.3: two other teams' products, tried as a user, issues labelled `launch-feedback`.
We tried three. None of the repositories has that label, so each issue's title starts with `[launch-feedback]`.

| Product | Tried by | Issues filed |
| --- | --- | --- |
| Team 5, Kickoff | Arda (Dec 8) | [OSPSD-Team-5#83](https://github.com/OSPSD-Team-5/OSPSD-Team-5/issues/83): signed-in drafting loops on "Agent needs one quick detail"; demo workspace praised |
| Team 4, Focus Day | Arda (Dec 8, after a testing swap Team 4 asked for in `#general`) | [OSPSD-Team-4#198](https://github.com/Tyler-Arciniaga/OSPSD-Team-4/issues/198): the progress preview names cards only by ID, and the class board was not reachable after a workspace invite (with Team 4 we found the cause the same day: a workspace member still has to join the board itself, and after joining, the list appeared in Focus Day); planning, booking and the Status screen praised |
| Team 2, Kickoff Handoff | Arda (Dec 8) | [OSPSD-Team-2#137](https://github.com/Airbus-A330/OSPSD-Team-2/issues/137): the assistant forgets earlier answers, so a kickoff never reaches a proposal; sign-in and setup page praised |

## 2. Feedback we received, and what we did with it

Until the evening of December 8 nobody had filed an issue on `samthropic/BASKD`: F1 to F3 came
from the course staff's reply to our launch post and from our own check of the launch path as a
new user. F4 to F9 are the six points of the first outside review, Team 4's
([#116](https://github.com/samthropic/BASKD/issues/116)), filed after their tester ran the
whole loop in a testing swap. F10 came from Team 5 on December 9, after the launch week
closed. Each one is tracked as a `launch-feedback` issue.

| # | Feedback | Source | Disposition |
| --- | --- | --- | --- |
| [F1 (#111)](https://github.com/samthropic/BASKD/issues/111) | Installing from the getting-started page failed: the README's download links pointed at the `v0.5.1` release, which was still a draft, so every link returned 404, and "latest release" still served `v0.4.0` | Our own new-user check, Dec 8 | **Fixed** Dec 8: `v0.5.1` published and now "latest". The coordinator verified it on macOS before publishing; Bryant verified it independently the same day on Linux ARM64 with the wheel ([comment](https://github.com/samthropic/BASKD/issues/111#issuecomment-7528872590)) |
| [F2 (#112)](https://github.com/samthropic/BASKD/issues/112) | Anyone outside our list of Google test users could sign in but not connect Google Calendar: Google showed "Access blocked: Prepd has not completed the Google verification process", because our Google app is in Testing mode | Our own new-user check, Dec 8; confirmed the same day by Team 4's tester, who signed in and was then blocked at `prepd connect google`. Team 5 avoided it by adding every course member's NYU address to their list (`#general`, Dec 6) | **Worked around, not fixed.** Our Dec 8 attempt to publish the app did not go through: Google requires a home page, a privacy policy and an authorized domain on the Branding page first, and we have none yet. Until then we add testers on request (Team 4's tester, Dec 8; 11 of the 100-user cap) |
| [F3 (#113)](https://github.com/samthropic/BASKD/issues/113) | "Very nice work Team 7! I'm a big fan of CLI tools and yours looks very functional." The TA suggested a CLI framework (Typer) and design ideas from terminaltrove.com | Hari Varsha (TA), `#general` thread on our launch post, Dec 3 | **Declined for this release, with a reason:** `prepd` ships as a single executable whose only third-party dependency is `keyring` (`AGENTS.md` §6), and Typer would add Click and Rich to every download. We kept the standard library's `argparse` and took the design point instead: every command already prints what to do next on each documented error |
| [F4 (#116)](https://github.com/samthropic/BASKD/issues/116) | macOS refused to start the downloaded `prepd` even after the checksum passed; asked for a Homebrew tap or Scoop bucket | Team 4 (Tyler Arciniaga), Dec 8 | **Documented, signing declined for now.** The README already gives the `xattr` command and the System Settings route, and the wheel (`uv tool install`, `pipx install`) avoids Gatekeeper entirely. Signing and notarizing needs a paid Apple Developer ID; a Homebrew tap that installs the wheel would be the cheaper fix if the project continues after the course |
| [F5 (#116)](https://github.com/samthropic/BASKD/issues/116) | `prepd login` sat with no output after a quiet spell; running `prepd version` first made it work | Team 4 (Tyler Arciniaga), Dec 8 | **Fixed** in [#117](https://github.com/samthropic/BASKD/pull/117): `login` now says it is contacting the service and that waking it can take up to a minute (it scales to zero) |
| [F6 (#116)](https://github.com/samthropic/BASKD/issues/116) | The README is long; a separate Getting Started page would help | Team 4 (Tyler Arciniaga), Dec 8 | **Planned.** The README carries the install, the agent guide and the API reference for three audiences. Moving the user path into its own page is the next docs change; until then, "Install prepd" is the first section |
| [F7 (#116)](https://github.com/samthropic/BASKD/issues/116) | "What's on my calendar tomorrow" offered a follow-up, but printed no `--conversation` line, so the next ask lost the context | Team 4 (Tyler Arciniaga), Dec 8 | **Fixed** in [#117](https://github.com/samthropic/BASKD/pull/117): the reply line now follows every answer, not only a question |
| [F8 (#116)](https://github.com/samthropic/BASKD/issues/116) | Ctrl+C printed a raw traceback ending in `[PYI-30009:ERROR]` | Team 4 (Tyler Arciniaga), Dec 8 | **Fixed** in [#117](https://github.com/samthropic/BASKD/pull/117): `prepd: stopped.` and exit code 130 |
| [F9 (#116)](https://github.com/samthropic/BASKD/issues/116) | Dropbox agendas are named `<event id>.md`; a name from the meeting title would be easier to find | Team 4 (Tyler Arciniaga), Dec 8 | **Declined, with a reason:** the event id is what makes a retry find the same agenda instead of writing a second one, and titles change and repeat. The prep card's title names the meeting and carries the event id, so the agenda can be found from the card |
| [F10 (#118)](https://github.com/samthropic/BASKD/issues/118) | On Windows 11 with `prepd-0.5.1-windows-x86_64.exe`, `prepd connect trello` answered "That is not a Trello token" to every freshly issued token; Google and Dropbox connected. The tester suspected a mismatched Trello key | Team 5 (Niriti Pahadi), Dec 9 | **Planned, not in the submitted release.** That message comes from the service's format check, which runs before Trello is contacted, so the key is not the cause, and two macOS users connected Trello against the same service. What reached the service was the token plus something else: most likely the literal `^V` that Ctrl+V sends at the hidden prompt in the classic PowerShell console, or a byte-order mark from the pipe. Not reproduced, because nobody on the team had a Windows machine. Workaround (right-click to paste, or Windows Terminal) and the planned client fix are in [our reply](https://github.com/samthropic/BASKD/issues/118#issuecomment-7709255326). Decided by Arda |

## 3. Fixes

| Fix | Verified by |
| --- | --- |
| F1: release published, README links resolve | Every README download link resolves without signing in, `releases/latest` points at `v0.5.1`, and a fresh `curl -LO` of `prepd-0.5.1-macos-arm64` + `SHA256SUMS` passes the checksum ([#111](https://github.com/samthropic/BASKD/issues/111), [release notes](https://github.com/samthropic/BASKD/releases/tag/v0.5.1)) |
| F2: outside users can connect Google Calendar | Team 4's tester signed in on Dec 8 (our first sign-in from outside the team), was blocked at the Calendar connection, and was then added as a test user. Publishing the app stays open |
| F5, F7, F8: `prepd login` announces the wait, every answer says how to follow up, Ctrl+C exits cleanly | One test per behaviour in [#117](https://github.com/samthropic/BASKD/pull/117), each failing without the change; `make check` green. Users get them with the next `prepd` release (`v0.5.2`); `v0.5.1` still behaves the old way |

## 4. Traction report

**Headline: Prepd had no users outside the team during launch week.** The numbers below say
so plainly rather than counting our own testing as traction.

Agent service requests by day (excluding `/health`), from Cloud Logging:

| Day (UTC) | Requests | What they were |
| --- | --- | --- |
| Dec 2 | 6 | Our own smoke checks after the Milestone 2 deploy |
| Dec 3 | 503 | Our own work: the Level 4.1 sign-in rollout (one Google sign-in, three provider connections), the deployed load test and the rollback drill (`docs/readiness/deployed-*.txt`) |
| Dec 4–8 | 5 | `GET /robots.txt` from crawlers. **Zero** sign-ins, conversations or proposals |

The API service saw the same pattern: 75 requests on Dec 3, then 3 in total for Dec 4–8, all
answered `403` because they had no credentials.

Against the success metrics in the brief (§6):

| Metric | Target | Launch week (users outside the team) | Our own testing (Dec 3) and pre-launch evaluation |
| --- | --- | --- | --- |
| S1: requests ending in an approved, fully executed change set | ≥ 50 % | No data: 0 requests | Evaluation: S1 5/5. In prod on Dec 3, the one real-account run (Arda's own Google, Dropbox and Trello) was approved and all three records landed |
| S1: approved vs edited vs rejected | recorded | No data | Dec 3: 16 approvals, 1 rejection across 25 conversations, almost all from the scripted load test |
| S1: median time to a proposal | ≤ 20 s | No data | Evaluation: 5.2 s median |
| S2: events listed match the calendar | 5 of 5 | No data | Evaluation: 5/5 |
| S3: a non-author completes a prep from the getting-started page | yes | **No**: the page's download links returned 404 from Dec 3 (F1) | Karthik verified a fresh checkout for `v0.3.0`; the `v0.5.x` path was never checked by a non-author before launch |
| Users who came back for a second session | n/a | 0 | n/a |
| Guardrails (no unapproved write, no duplicates, no cross-user reads, no credentials in logs) | never break | Not exercised by outside users | No breaches. The only security events were 2 rejected requests with unknown tokens on Dec 3 |

**User quotes.** One, from the course staff: "I'm a big fan of CLI tools and yours looks very
functional" (Hari Varsha, `#general`, Dec 3, F3). It is praise of the interface's look, not
evidence that someone got value from a prepared meeting, so we do not count it as traction.

**After the fixes (Dec 8), kept apart from the launch-week numbers above.** One outside user:
Team 4's tester, in a testing swap Team 4 asked for in `#general`. Between 4:03 and 4:31 PM ET
they signed in, were blocked at the Google Calendar connection (F2), and after we added them as
a test user connected Google Calendar, Dropbox and Trello, asked for a meeting, and approved
the proposal at 4:20 PM. That is one complete ask → proposal → approval loop by someone outside
the team, then four more conversations. Their one failed request was `prepd ask --background`,
which production refuses on purpose with a message to run in the foreground (README: "once
enabled on the service"). Counted from the agent's request logs. One tester is not traction, but it is
the first outside run of the product's core loop.

## 5. Retrospective

### Which assumptions in the brief were right, and which were wrong?

- **Right: the other teams' packages held up (assumption 4).** Team 3's Dropbox storage and
  Team 4's Trello tracker did not fail in any prod run we logged. Pinning tags worked.
- **Right: the propose-then-approve loop is safe.** No write without an approval in 35
  evaluation runs and in every prod run.
- **Untested: coordinators want to approve rather than let the agent write (assumption 1).**
  It is the product's core bet, and launch week produced no evidence either way. The three
  outside conversations planned in DISCOVERY.md §2 were never held.
- **Wrong: "users are comfortable in a terminal" was enough to reach them.** The brief chose
  the CLI over a web client so we could do one interface well. We did not price in that every
  extra install step costs users. Team 5 shipped a hosted web app, and other teams were asking
  for testers at the same time. A CLI that must be downloaded, checksummed and then signed in
  through Google loses most users before the first request, and ours lost all of them.
- **Wrong, unstated: "a launch post brings users."** We posted once on Dec 2 and never
  checked who arrived. Usage was visible in the logs from the first day, and nobody looked.

### What did users do that we did not expect?

Almost nothing, and that is the finding. The one outside reviewer judged the product by the
CLI's look and feel, not by the meeting it prepared (F3). And the two most important problems
(F1, F2) were not reported by anyone: users who hit a 404 or a Google "access blocked" page
did not file an issue, they just left. Silence was the signal, and we were not watching it. The one
outside user who did get in treated `prepd` as a conversation: they answered the agent's offer
with a fresh `prepd ask`, expecting it to remember, and lost the context (F7). We had designed
follow-ups around the agent asking a question, not around the user taking it up on an offer.

### What would we change about how we planned the work?

1. **Freeze the launch path at the launch post.** On Dec 3, the day after the post, we switched
   prod to per-user sign-in and changed how `prepd` is installed. Both were Level 4 and
   release requirements, but they changed what a new user had to do without anyone repeating
   the getting-started steps. Next time: any change to install or sign-in after launch
   re-runs the getting-started page from a fresh account before it ships.
2. **Make "a stranger can install and sign in" a release gate**, checked by someone outside
   the team or from an account not on any allow-list, not only `make check` on a fresh
   checkout.
3. **Do not let one verifier block a release that users depend on.** The `v0.5.0` and `v0.5.1`
   drafts waited five days for the fresh-checkout check. Name two possible verifiers per
   release, with a deadline.
4. **Give launch week an owner and a daily number.** Nobody owned "get users" after the
   post. One person checks requests per day each morning and posts it in the team chat. A day with
   zero requests is an incident.
5. **Put the outside conversations on the calendar with a name and a date**, not "during
   launch week". They were the only way to test assumption 1.

### Blameless postmortem: Prepd could not be installed or signed into during launch week

- **Impact.** From Dec 3 to Dec 8, a new user following our getting-started page could not
  install `prepd` (404 on every download link), and could not connect Google Calendar unless
  their Google address was one of our 10 test users. No user outside the team completed, or as far as the
  logs show even started, a session. Course staff and other teams who tried would have hit a
  dead end.
- **Timeline (ET).**
  - Dec 2, 5:55 PM: `v0.4.0` released (Milestone 2). 6:37 PM: launch post in `#general`.
  - Dec 3, morning: prod switched to per-user sign-in (`user_auth=true`). Shared demo keys
    stop working; Google sign-in is in Testing mode with 10 listed users.
  - Dec 3, 3:18 PM: README on `main` now tells users to download the `v0.5.1` files. The
    `v0.5.1` tag builds a **draft** release (by design, `AGENTS.md` §5), so its links return
    404. "Latest release" still serves `v0.4.0`.
  - Dec 4–8: zero sign-ins, conversations or proposals. No alert fires: our alerts cover error
    rates and latency, and no traffic means no errors.
  - Dec 8: found while writing this report, from the request counts in §4.
- **Contributing causes.**
  - The release process holds a release as a draft until a second teammate verifies it,
    which is right, but the README on `main` already pointed at the unpublished files.
  - The Google consent screen stayed in Testing mode after launch; the checklist in
    `docs/HUMAN_STEPS.md` §9 lists adding test users, not opening sign-in to the public.
  - Monitoring watched for failures, not for absence of use.
  - No one re-ran the getting-started page as a new user after the Dec 3 changes.
- **Follow-up actions.**

  | Action | Owner | Status |
  | --- | --- | --- |
  | Publish the release so the README's links work (F1) | Arda (coordinator), a second teammate (verifier) | Done Dec 8; teammate check done the same day (Bryant, Linux ARM64 wheel; the Windows and Linux x86-64 executables not run by a person) |
  | Open Google Calendar access beyond the test-user list (F2): add a home page and privacy policy, authorize and verify the domain, then publish the app | Arda | Open. Publishing failed on Dec 8 for lack of those pages; testers are added on request meanwhile |
  | README links point at "latest release" files only after that release is published (change the release PR checklist in `AGENTS.md` §5) | Arda | Planned |
  | Add a "no agent requests in 24 h" alert next to the error alerts in `infra/observability.tf` | Arda | Planned |
