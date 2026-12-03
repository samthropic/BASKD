# Human steps: credentials, access and permissions

Everything in this file requires a person with a browser and the right account. None of it is
automated and none of it should be: these are the decisions and secrets a team is accountable
for. Do them **once per team**, early (the handout: "Verify access before assigning substantial
implementation work. Raise access or cost problems with staff early.").

Estimated time: 20-30 minutes for §1-§4 if nothing is blocked by an organisation policy.

## 0. Who does what (fill in)

| Role | Person | Why it matters |
| --- | --- | --- |
| Google Cloud project owner | Arda Dinc (project `baskd-calendar`) | Can create/delete the service account and its keys; should be a **personal** Google account (see §1 caveat) |
| Test-calendar owner | Arda Dinc ("BASK'D test calendar") | The calendar lives in their Google account; they can revoke the robot's access at any time |
| Key custodians | all developers | Each has the key file locally under `secrets/`; nobody has it in git, chat, or email |
| GitHub repository admin | _TBD_ | Sets repository secrets (§4) and branch protection (§5) |
| Staff contact for access/cost problems | course staff via `#help` | Raise early, as the handout asks |

Record who holds these roles in `docs/TEAM_AGREEMENT.md`.

## 1. Google Cloud: project, API, service account, key

> **Caveat first.** University or company Google accounts are often under an organisation
> policy (`iam.disableServiceAccountKeyCreation`) that blocks creating service-account keys,
> and Google Workspace admins often restrict sharing calendars with outside accounts. **Use a
> personal Gmail account** for both the Cloud project and the test calendar; it avoids both
> problems. Nothing here costs money: the Calendar API has no charge and a generous free quota.

1. Go to <https://console.cloud.google.com/> signed in with the personal account. Create a new
   project, e.g. `baskd-calendar`. (A project is just a container for the API and the robot.)
2. **Enable the API:** menu → *APIs & Services* → *Library* → search "Google Calendar API" →
   *Enable*.
3. **Create the robot identity:** *IAM & Admin* → *Service Accounts* → *Create service
   account*. Name: `baskd-calendar`. Skip the optional "grant access" steps; the robot needs
   **no IAM roles** (Calendar access is granted by sharing a calendar with it, not by IAM).
   Note the generated email, which looks like
   `baskd-calendar@baskd-calendar.iam.gserviceaccount.com`.
4. **Create a key:** open the service account → *Keys* → *Add key* → *Create new key* →
   *JSON* → *Create*. A file downloads. Move it to the repo as
   `secrets/service-account.json` (the `secrets/` directory is git-ignored; `git status` must
   never show it). Share it with teammates through the team password manager, not chat.

If step 4 fails with a policy error, you are in an organisation-managed account: switch to a
personal account, or ask staff. Fallback if service accounts are impossible for the whole
team: an OAuth "Desktop app" client with a one-time browser consent producing a refresh
token. That requires a code change in `baskd/providers/google.py::load_credentials`; open an
issue before going down that path.

## 2. The shared test calendar

1. Go to <https://calendar.google.com/> as the calendar owner. In the left sidebar, *Other
   calendars* → **+** → *Create new calendar*. Name: `BASK'D test calendar`. Create.
2. Open the new calendar's *Settings and sharing*. Under **Share with specific people or
   groups** → *Add people* → paste the service-account email from §1.3 → permission **Make
   changes to events** → *Send*. (Not "Make changes and manage sharing": least privilege.)
3. Optionally add teammates with *See all event details* so everyone can watch the demo.
4. Scroll to **Integrate calendar** and copy the **Calendar ID** (ends in
   `@group.calendar.google.com`). That value is `BASKD_GOOGLE_CALENDAR_ID`.

Rules for this calendar: it is **disposable**. Tests create and delete events in it; anybody
may delete anything in it; never share a personal calendar with the robot.

## 3. Verify locally (every developer)

```bash
cp .env.example .env
# edit .env: BASKD_PROVIDER=google, BASKD_GOOGLE_CALENDAR_ID=<from §2.4>,
#            BASKD_GOOGLE_CREDENTIALS_FILE=secrets/service-account.json
uv sync --locked
uv run pytest -m integration -ra       # expect 4 passed, 0 skipped
```

If you see:

- `access_denied ... Calendar not found or not shared` → §2.2 was skipped or the ID is
  wrong.
- `Google rejected the service-account credentials` → the key file is corrupt/revoked, or the
  machine clock is off by minutes (JWT signing is time-sensitive).
- `FileNotFoundError: Google credentials file not found` → path in `.env` is relative to the
  directory you run from.
- Everything is `SKIPPED` → `.env` is not being read (wrong directory) or `BASKD_PROVIDER` is
  not `google`.

Then `make run` and `make demo`, and look at the calendar in the browser while the demo runs.

## 4. GitHub Actions secrets (repository admin)

Repository → *Settings* → *Secrets and variables* → *Actions* → *New repository secret*:

| Secret | Value |
| --- | --- |
| `BASKD_GOOGLE_CREDENTIALS_JSON` | The **entire contents** of `secrets/service-account.json` |
| `BASKD_GOOGLE_CALENDAR_ID` | The calendar ID from §2.4 |

Then run the CI workflow manually once (*Actions* → *CI* → *Run workflow*) and confirm the
"Integration (real Google Calendar)" job passes. Until the secrets exist, that job prints a
notice and skips; nothing else is affected.

## 5. Branch protection (repository admin)

Repository → *Settings* → *Branches* (or *Rules → Rulesets*) → protect `main`:

- Require a pull request before merging, with **1 approval**, and dismiss stale approvals.
- Require status checks to pass: `Lint, types, unit tests`, `Docker image builds and
  serves /health` and `prepd package installs and runs alone` (the integration job cannot be
  required because it legitimately skips on forks).
- Require branches to be up to date before merging; block force-pushes and deletions.

Also enable *Settings → General → Pull Requests → Allow squash merging* (our merge strategy)
and consider disabling merge commits.

## 6. Security hygiene

- **What the key can do:** act as the robot on Google APIs within the `calendar.events`
  scope. Its blast radius is exactly the calendars shared with it (one, if you follow §2).
- **Where the key may live:** developer laptops under `secrets/`, the team password manager,
  GitHub Actions secrets. Nowhere else. Never paste it into an issue, a PR, Slack, or an AI
  assistant.
- **If it leaks** (or someone leaves the team): Cloud Console → service account → *Keys* →
  delete the key → create a new one → update the password manager and the GitHub secret →
  everyone replaces `secrets/service-account.json`. Takes 5 minutes; do it without debate.
- **End of course:** delete the service account (or the whole project) and the test calendar.
- **The API itself has no authentication.** Run it on `127.0.0.1` only until the
  authentication issue in `docs/NEXT_STEPS.md` is done.

## 7. Access checklist (tick before assigning implementation work)

- [x] Cloud project exists; Calendar API enabled
- [ ] Service account created; key stored in `secrets/` by every developer; in the password manager
- [x] Test calendar created and shared with the robot ("Make changes to events")
- [ ] Every developer has run `uv run pytest -m integration` successfully
- [ ] GitHub secrets set; manual CI run shows the integration job green
- [ ] Branch protection on `main` enabled
- [ ] Roles in §0 filled in and copied to `docs/TEAM_AGREEMENT.md`

## 8. HW3: the Dropbox and Trello test accounts (#62)

The HW3 workflow uses Team 3's or Team 1's Dropbox storage and Team 4's Trello issue tracker
with **one test account each**. Use throwaway accounts made for the course, never anyone's
personal Dropbox or Trello: whoever creates them can revoke them, and the deployed service can
write to them. About 30 minutes.

**Quickest route:** after `terraform apply` has created the secrets, run
`python scripts/hw3_accounts.py prod`. It opens each page below in turn, asks for every value
with hidden input, gets the Dropbox refresh token with Dropbox's own code flow (no redirect URI
or storage package needed), checks the values with Dropbox and Trello, stores them in Secret
Manager and prints `trello_list_id`. The manual steps follow.

**Dropbox (both storage packages use the same three values):**

1. Sign in to the test Dropbox account and open the [App Console](https://www.dropbox.com/developers/apps).
   Create an app with **Scoped access** and **App folder** access (the service then only
   sees its own folder), and name it, for example, `baskd-hw3-test`.
2. On the app's **Permissions** tab, enable the scopes Team 3's README lists:
   `account_info.read`, `files.metadata.read`, `files.metadata.write`, `files.content.read`
   and `files.content.write`, then **Submit**.
3. On the **Settings** tab, add the redirect URI `http://localhost:8080/oauth/callback` and
   copy the **App key** and **App secret**.
4. Get a long-lived refresh token with Team 3's login command, run from this repository
   (`uv sync` installs their package):

   ```bash
   export DROPBOX_APP_KEY=<app key> DROPBOX_APP_SECRET=<app secret>
   export DROPBOX_REDIRECT_URI=http://localhost:8080/oauth/callback
   uv run python -m dropbox_client_impl login     # approve in the browser
   ```

   It saves the token in `.dropbox_token.json` (git-ignored). Copy its `refresh_token` value
   into `DROPBOX_REFRESH_TOKEN`, then delete the file. `uv run python -m dropbox_client_impl
   check` confirms the three values work.

**Trello (Team 4's package):**

1. Sign in to the test Trello account, create a board (for example "BASK'D HW3 test") with
   one list for prep issues, and add one card to it.
2. In the [Trello developer portal](https://trello.com/power-ups/admin), create an app,
   open its **API key** page and copy the key (`TRELLO_API_KEY`).
3. Open this URL with the key filled in and approve read and write access; copy the token
   (`TRELLO_TOKEN`). `never` keeps it valid through the demos; revoke it at the end of the course
   under the account's **Applications**:
   `https://trello.com/1/authorize?expiration=never&scope=read,write&response_type=token&key=<TRELLO_API_KEY>`
4. Open the card from step 1, add `.json` to its URL, and copy the top-level `idList`
   (`TRELLO_LIST_ID`, 24 hexadecimal characters). The list id is not secret; it goes in
   `trello_list_id` in the Terraform variables.

**Where the values go:** the team password manager, your own `.env` for local runs, and Secret
Manager for Cloud Run (`scripts/add_workflow_secrets.sh prod`, then `staging`; see
`infra/README.md`, step 2b). Never in the repository, an issue, a PR or chat. If one leaks:
regenerate the Dropbox app secret or revoke the Trello token, update the password manager, and
run the script again; the service picks up the latest version on its next revision.

- [ ] Dropbox test account, app, and the three values in the password manager
- [ ] Trello test account, board, list, and the three values in the password manager
- [ ] `uv run --env-file .env pytest -m integration tests/integration/test_meeting_prep_real.py`
      passes with `BASKD_PROVIDER=google`, `BASKD_WORKFLOW_STORAGE=team3`,
      `BASKD_WORKFLOW_ISSUES=team4` (then again with `team1`)

---

## 9. Level 4.1: sign-in and per-user connections

**Done for prod on Dec 3** (there is no staging environment, so 9.6 went straight to prod) and
checked end to end: sign-in, all three connections, and one approved proposal that landed only
in the signed-in user's own calendar, Dropbox and Trello. What surprised us is written into
the steps below. Before that, the services ran in shared-account mode (`user_auth = false`). Do the steps in order; each
value goes into the team password manager and Secret Manager, never into the repository, an
issue, a PR or chat. One redirect URI is used everywhere: `http://127.0.0.1:8765/callback`
(the `prepd` client listens there while a browser step runs).

**9.1 Google OAuth client (sign-in and Calendar).** In the Google Cloud console of the
`baskd-calendar` project:

1. *APIs & Services → OAuth consent screen*: user type **External**, publishing status
   **Testing**. App name "Prepd", support email a team address. Scopes: `openid`, `email`,
   and `https://www.googleapis.com/auth/calendar.events` (a sensitive scope: in Testing only
   listed test users can grant it, and refresh tokens expire after 7 days. Publishing the app
   removes both limits but needs Google's verification).
2. **Add test users**: every teammate, and every member of the course staff who will review
   (their Google addresses). Someone not on this list sees "access blocked" at sign-in.
3. *Credentials → Create credentials → OAuth client ID*: type **Web application**, authorized
   redirect URI `http://127.0.0.1:8765/callback`. Copy the client id and client secret.

**9.2 Dropbox app.** In the [Dropbox App Console](https://www.dropbox.com/developers/apps):
create an app with **Scoped access** and, if you can, **App folder** access (Prepd then sees
only its own folder). Permissions: `account_info.read`, `files.metadata.read`,
`files.content.read`, `files.content.write`. Redirect URI
`http://127.0.0.1:8765/callback`. Copy the app key and app secret. On the **Settings** tab, under *Development users*, click
**Enable additional users**: until you do, only the app's owner can link it, and everyone else
gets "This app has reached its user limit". After that a development app takes up to 500
users; apply for production before a wider audience. (Prod reuses the HW3 app,
`baskd-hw3-team7`, so its existing `dropbox-app-secret` already holds the secret.)

**9.3 Trello key.** In the [Trello Power-Up admin](https://trello.com/power-ups/admin): create
a Power-Up (or reuse the HW3 one), open **API key**, copy the key. It is not a secret. Users
authorize it themselves in `prepd connect trello`; no shared token is involved. (Prod reuses
the HW3 key from the `trello-api-key` secret.)

**9.4 Keys the services need.**

```bash
uv run python -m baskd.identity secrets/assertion      # writes a private and a public PEM
uv run python -c "from baskd.connections.vault import generate_key; print(generate_key())"
```

The first command's private key is for the agent service only, the public key for the API
service. The second prints the token-encryption key (API service only). `secrets/` is
git-ignored. Losing the encryption key means every user reconnects; leaking it together with
a database copy exposes provider tokens, so store it only in Secret Manager and the password
manager.

**9.5 Secret Manager and the connection database** (after `terraform apply` has created the
empty secrets; names for `prod`, staging adds `-staging` after `baskd`):

```bash
gcloud secrets versions add baskd-assertion-private-key --data-file=secrets/assertion/assertion-private.pem
printf %s '<fernet key>'           | gcloud secrets versions add baskd-token-encryption-keys --data-file=-
printf %s '<google client secret>' | gcloud secrets versions add baskd-google-oauth-client-secret --data-file=-
gcloud sql databases create connections --instance=baskd-agent
gcloud sql users create baskd_api --instance=baskd-agent --prompt-for-password
printf %s 'postgresql://baskd_api:<password>@/connections?host=/cloudsql/<connection name>' \
  | gcloud secrets versions add baskd-connections-database-url --data-file=-
```

Then import both, or the next apply tries to create them and fails (Cloud SQL refuses a
PostgreSQL user without a password, as for the agent's user):

```bash
cd infra
terraform import -var-file=prod.tfvars 'google_sql_database.connections[0]' projects/baskd-calendar/instances/baskd-agent/databases/connections
terraform import -var-file=prod.tfvars 'google_sql_user.connections[0]' baskd-calendar/baskd-agent/baskd_api
```

**9.6 Switch it on.** First make sure the API service runs an image with the Level 4.1 code:
Terraform ignores the API image (`deploy.yml` sets it from a release tag), and an API without
it loses the shared credentials without understanding sign-in. On Dec 3 we moved it by hand
(`gcloud run deploy baskd --image <digest> --no-traffic --tag rc-…`, then
`gcloud run services update-traffic baskd --to-latest`); serving `LATEST` also means the
revision Terraform creates next gets the traffic. In the Terraform variables: `user_auth = true`, `agent_database =
true`, `assertion_public_key` (contents of `assertion-public.pem`), `google_oauth_client_id`,
`dropbox_app_key`, `trello_api_key`, and optionally `signup_allowlist`. Apply to **staging**
first. From then on the API no longer receives the shared Dropbox and Trello credentials, and
`prepd prep` and the old demo script (which call the API directly) stop working against that
environment.

**9.7 Check it as an outsider would.** Someone outside the team follows README "Getting
started with your own accounts": `prepd login`, the three `prepd connect` commands, one
`prepd ask` + `prepd approve`, then a day later `prepd ask` again without setup, and `prepd
disconnect dropbox`. Fix every confusing step in the README.

**If something leaks:** the Google client secret or Dropbox app secret: regenerate it in the
provider console and add a new secret version. The assertion private key: make a new pair,
update both the secret and `assertion_public_key`, apply. The encryption key: add a new key
*in front* of the old one (`new,old`), then drop the old one after every user has
reconnected or the rows have been re-encrypted.

- [x] Google consent screen in Testing, with teammates and course staff as test users (Dec 3: 10 users)
- [x] Google OAuth client (Web application) with the loopback redirect URI
- [x] Dropbox app with the four permissions, the redirect URI and additional users enabled
- [x] Trello API key
- [x] Assertion key pair and token-encryption key generated; all five secrets have a version
- [x] `user_auth = true` applied to prod (no staging environment exists)
- [ ] An outsider completed the getting-started page end to end

---

## 10. Releases people install: attestations and PyPI

Every `v*` tag makes `release.yml` attach the `prepd` wheel, sdist and executables to a draft
release, with `SHA256SUMS` and a build provenance attestation per file. That part needs no
setup: the repository is public, and the workflow asks for the permissions it needs.

**10.1 Check a draft before publishing** (the verifying teammate, AGENTS.md §5 step 4). On
your own machine, with the file for your OS from the draft:

```bash
gh release download v0.5.1 --repo samthropic/BASKD --pattern 'prepd-0.5.1-macos-arm64' --pattern SHA256SUMS
shasum -a 256 --ignore-missing -c SHA256SUMS            # Linux: sha256sum --ignore-missing -c
gh attestation verify prepd-0.5.1-macos-arm64 --repo samthropic/BASKD
```

Then install it as the README says and run `prepd login` and one `prepd ask`. On Windows and
macOS also note what the system said when the file first ran (SmartScreen, Gatekeeper): the
executables are not signed with a Microsoft or Apple certificate. Buying those certificates
and signing in the workflow is what would remove the warnings; we have not done it.

**10.2 PyPI (optional, once).** Until this is done `pypi.yml` skips itself and `prepd` installs
from the release files only. Nobody needs a PyPI token:

1. One teammate creates a [PyPI](https://pypi.org/) account with two-factor authentication
   and a second teammate is added as owner after the first upload (bus factor).
2. On PyPI: *Your account → Publishing → Add a new pending publisher* (GitHub). Project name
   `prepd`, owner `samthropic`, repository `BASKD`, workflow `pypi.yml`, environment `pypi`.
3. On GitHub: *Settings → Environments → New environment* `pypi`; add required reviewers if
   an upload should wait for a second person.
4. *Settings → Secrets and variables → Actions → Variables*: `PYPI_PUBLISH` = `true`.
5. Publish the next release. The workflow downloads that release's wheel and sdist, checks
   them against `SHA256SUMS` and their attestation, and uploads them unchanged. A version on
   PyPI can never be replaced, only yanked, which is why this runs after the release is
   verified and published, not on the tag.
6. Change the README ("`prepd` is not on PyPI yet") and tick the box below.

- [ ] A teammate on Windows and one on macOS installed a released executable and signed in
- [ ] `main` branch protection requires the `prepd package installs and runs alone` check
- [ ] PyPI pending publisher, `pypi` environment and `PYPI_PUBLISH` set (optional)
