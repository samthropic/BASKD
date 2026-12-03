# Prepd CLI Demo

**Team 7 — BASK'D | HW3 Milestone 2**

Prepd is a meeting preparation tool that combines three verticals: calendar, cloud storage, and issue tracking. This demo shows the fixed meeting-preparation workflow (S3 in the [product brief](BRIEF.md)) and how the CLI handles a partial provider failure. The fixed workflow uses the existing BASK'D API service without requiring a language model.

## 1. Getting started

From the BASKD repository, install the locked project dependencies and start the API service using the in-memory implementations:

```bash
uv sync --locked
make run-memory
```

- `uv sync --locked` installs the dependencies specified by the project's lockfile, including the `prepd` command.
- `make run-memory` starts the API service on `http://localhost:8000` with in-memory calendar, storage, and issue tracker implementations. This allows the workflow to be tested without real provider credentials.
- In a second terminal, run `uv run prepd ...` from the repository directory. `uv run` executes the CLI in the project's Python environment.

These are the local setup commands documented in the [CLI README](../../clients/prepd/README.md). The screenshots below show CLI output; they do not independently establish which provider configuration was used.

## 2. Successful meeting preparation

### Command

```bash
uv run prepd prep --title "Sync with Team 5" \
  --start 2026-12-08T15:00:00-05:00 \
  --end 2026-12-08T15:30:00-05:00 \
  --agenda "- contract mismatches"
```

This command prepares a 30-minute meeting with Team 5 on December 8, 2026, from 3:00 to 3:30 PM Eastern Time, with contract mismatches as the agenda topic.

| Command or argument | Purpose |
| --- | --- |
| `uv run` | Runs the command using the project's Python environment. |
| `prepd` | Starts the Prepd command-line interface. |
| `prep` | Runs the fixed meeting-preparation workflow directly through the API service, without the agent or model. |
| `--title "Sync with Team 5"` | Specifies the meeting title. The quotation marks keep the title together as one argument. |
| `--start 2026-12-08T15:00:00-05:00` | Sets the meeting start using an ISO 8601 timestamp with an explicit UTC offset. |
| `--end 2026-12-08T15:30:00-05:00` | Sets the meeting end. It must be later than the start. |
| `--agenda "- contract mismatches"` | Supplies the agenda as Markdown text. The leading hyphen represents a bullet point in the saved agenda. |

Alternatively, `--agenda-file path/to/agenda.md` reads the agenda from a local UTF-8 file. It cannot be used together with `--agenda`.

The CLI sends a JSON request to `POST /workflows/meeting-prep`. The API service executes the workflow through the shared contracts for the three verticals. The client does not contact the providers directly.

### Output

![Successful meeting preparation](successful-meeting-prep.webp)

The output shows the following completed steps:

1. **Calendar event created:** The event is titled `Sync with Team 5`. The API returns the start and end times in UTC (`20:00:00Z` to `20:30:00Z`), which represent the same 3:00–3:30 PM Eastern meeting. The calendar provider returns an event ID.
2. **Agenda document saved:** The agenda is stored at `/baskd/meeting-prep/<event_id>.md`. The workflow generates Markdown containing the meeting title, start time, end time, calendar event ID, and agenda content.
3. **Prep issue created:** The issue title follows the format `Prep: Sync with Team 5 [evt:<event_id>]`. The event tag connects the issue to the calendar event and helps the workflow find an existing issue during recovery.

The same event ID connects the three records. The success response contains the event, document, issue, and completed steps. The CLI prints `Meeting prepared.` after receiving HTTP 201 and exits with code 0. The screenshot demonstrates that the CLI reported successful completion of the workflow; it does not include separate screenshots of the records inside the providers.

## 3. Partial failure and recovery

### Reproducing a controlled storage failure

The API supports a controlled failing storage implementation. For a local failure demonstration, stop the local API server if it is already using port 8000, then start it with:

```bash
BASKD_PROVIDER=memory BASKD_WORKFLOW_STORAGE=failing BASKD_WORKFLOW_ISSUES=memory \
  uv run uvicorn baskd.app:create_app --factory --port 8000
```

This keeps the calendar and issue tracker in memory while deliberately making storage unavailable. In another terminal, run the same meeting-preparation command from Section 2.

### Output

![Provider failure and resume instructions](provider-failure.webp)

The screenshot shows that the calendar event was created successfully, but the agenda document could not be saved because storage was temporarily unavailable. The API stops at `save_agenda`, so the prep issue step is not reached.

Instead of reporting the entire workflow as successful or deleting the event, the API returns a structured error containing the failed step and the completed steps. The CLI displays:

- `Agenda document failed` — identifies the failed step and its reason.
- `Calendar event done` — identifies the previously completed step and the existing event ID.
- `NEXT STEP` — provides a command that resumes the workflow using the existing event.

### Resume command

The CLI prints the original command with an additional `--event-id` argument. For example, using the event ID from the failure screenshot:

```bash
uv run prepd prep --title "Sync with Team 5" \
  --start 2026-12-08T15:00:00-05:00 \
  --end 2026-12-08T15:30:00-05:00 \
  --agenda "- contract mismatches" \
  --event-id 1fdf53d872f44786b17eef5e20960463
```

`--event-id` tells the API to look up the existing calendar event instead of creating a new one. Use the ID returned by your own failed run, not the example ID, and retry only once storage is available again and the original event is still accessible.

The workflow is designed to recover as follows:

| Step | Behavior on resume |
| --- | --- |
| Calendar | Retrieve the event by its ID rather than creating another event. |
| Storage | Save the agenda to the path derived from that event ID. If the create operation reports a conflict, look up the existing record. The first saved agenda wins. |
| Issue tracker | Search the newest 100 issues for the matching event tag. Create a prep issue only if no matching issue is found. |

The workflow does not automatically retry or roll back completed operations. Resending the original command **without** `--event-id` can create a duplicate event. Resuming with an event ID that no longer exists will fail. In particular, restarting an in-memory calendar server clears its events, so a local restart to change the storage configuration is not sufficient to demonstrate successful recovery. Use a calendar that preserves the event or a controlled test that retains the calendar state while restoring storage.

**Verification scope:** The second screenshot demonstrates the failure message, completed-step reporting, and generated recovery command. It does not show a successful resumed run or independently verify that no duplicate records were created. The issue lookup is bounded, and conflict handling has a known folder-versus-file limitation tracked in [issue #77](https://github.com/samthropic/BASKD/issues/77).

## 4. Fixed workflow vs. natural-language agent

The screenshots demonstrate `prepd prep`, not the language-model-driven agent. The agent interface is a separate feature of Prepd (S1 and S2 in the product brief). Once the agent service is running and the team has supplied an access key, the CLI also supports:

```bash
export PREPD_AGENT_URL="http://localhost:8100"
export PREPD_KEY="<your access key>"

uv run prepd ask "What meetings do I have next week?"
uv run prepd ask "Schedule a 30-minute sync with Team 5 on December 8 at 3pm Eastern and prep an agenda about contract mismatches"
uv run prepd approve <proposal-id>
```

Replace the placeholders with your issued credentials and the proposal ID returned by the agent. Use the deployed agent URL from the [repository README](../../README.md#prepd-the-meeting-prep-agent-hw3-milestone-2) when testing the deployed product instead of a locally running agent.

| Command | Purpose |
| --- | --- |
| `ask` | Sends a natural-language request to the agent service. It can answer a read-only question or propose a meeting-preparation change set. |
| `approve <proposal-id>` | Retrieves and displays the pending proposal, asks for confirmation, and sends the exact proposal's payload hash for approval. |
| `reject <proposal-id>` | Rejects a pending proposal without applying its changes. |
| `ask "..." --conversation <conversation-id>` | Continues an existing conversation. |
| `cancel <conversation-id>` | Stops a conversation and cancels its pending proposals. It does not undo completed changes. |

The current release uses shared test provider accounts rather than individual provider accounts. Do not enter private or sensitive information. These commands are documented for context; neither screenshot demonstrates a real-model request, agent approval, or cancellation.

## 5. Implementation references

- [CLI instructions and configuration](../../clients/prepd/README.md)
- [CLI argument parsing and request handling](../../clients/prepd/src/prepd/cli.py)
- [CLI output and recovery command generation](../../clients/prepd/src/prepd/render.py)
- [Meeting-prep API endpoint](../../src/baskd/api/workflows.py)
- [Three-vertical workflow and recovery logic](../../src/baskd/workflow/meeting_prep.py)
- [Prepd implementation PR #78](https://github.com/samthropic/BASKD/pull/78)

Together, these screenshots provide evidence for the fixed-workflow CLI's success path and controlled failure reporting. They show how Prepd makes the result of each workflow step visible to the user and provides actionable recovery instructions when a dependency fails.
