# task-connect

Links your **OpenProject** work packages with **Habitica** To-Dos and/or **Google Tasks**,
in both directions. Turn on one app or both.

| What happens | Result |
|---|---|
| A work package is assigned to you in OpenProject | A task appears in each app (title, link, description, due date; in Habitica, difficulty from priority) |
| You edit the work package (title, description, due date, priority) | The tasks are updated |
| You complete the task in **any** app | The work package is set to **Closed** (configurable) with a comment, and the task is completed in the other app too |
| The work package is closed in OpenProject | The tasks are completed (in Habitica you still earn XP and gold) |
| The work package is deleted or reassigned to someone else | The tasks are removed |
| A closed work package is reopened | Fresh tasks are created |

Your own tasks are never touched: only tasks created by this tool are managed.

## How the link works

The link is stored in the task itself, so there is no database or state file: you can run
the tool from anywhere (your PC, a server, a scheduled GitHub Action) and it picks up where
it left off.

- **Habitica:** each To-Do gets the **alias** `op-<work package id>` (for example `op-123`).
- **Google Tasks:** tasks go into their own task list (default **OpenProject**), and the
  first line of each task's notes reads `OpenProject #123 · <project>`. Keep that line: if
  you delete it, the tool no longer recognises the task and creates a new one.

OpenProject is the source of truth for the task details. If you rename a linked task, the
next sync puts back the OpenProject title. Completing it is the only change that flows back
to OpenProject.

## Setup

1. **Get your keys**
   - OpenProject: *Avatar → My account → Access tokens → API → + API token*.
     (An administrator may need to enable *Administration → API → Enable REST web service*.)
   - Habitica (optional): *Settings → Site Data* (<https://habitica.com/user/settings/siteData>):
     copy **User ID** and **API Token**.
   - Google Tasks (optional): see [Google Tasks setup](#google-tasks-setup).

2. **Install** (Python 3.10+):

   ```bash
   git clone https://github.com/epb5030/task-connect.git
   cd task-connect
   uv sync --locked       # or: pip install .
   cp .env.example .env   # then fill in OpenProject and at least one app
   ```

   With [uv](https://docs.astral.sh/uv/), the exact versions pinned in `uv.lock` are
   installed; run the commands below as `uv run task-connect …`. With pip, run them as shown.

3. **Check the connection and settings:**

   ```bash
   task-connect check
   ```

   This signs in to both apps, confirms the "done" status exists (it lists the available
   statuses if not) and counts the matching work packages.

4. **Preview, then sync:**

   ```bash
   task-connect sync --dry-run   # prints what would change, changes nothing
   task-connect sync
   ```

## Google Tasks setup

Google needs a one-time sign-in that gives the tool a **refresh token**. You do this once,
on your own computer.

1. In the [Google Cloud console](https://console.cloud.google.com/), create a project (or
   pick one) and enable the **Google Tasks API** (*APIs & Services → Library*).
2. Set up the **OAuth consent screen** (*Google Auth platform*): user type *External* (or
   *Internal* for a Google Workspace organisation), and add yourself as a test user.
3. **Publish the app** (*Audience → Publish app*). While an External app is in *Testing*,
   Google expires its refresh tokens after **7 days**, and the scheduled sync would stop.
   A published app that only you use doesn't need Google's verification. Google shows an
   "unverified app" warning once, when you sign in. *Internal* apps don't have this limit.
4. Create an **OAuth client** (*Clients → Create client*) of type **Desktop app**, and copy
   its client ID and secret into `GOOGLE_CLIENT_ID` and `GOOGLE_CLIENT_SECRET`.
5. Run, on your own computer:

   ```bash
   task-connect google-auth
   ```

   Your browser opens; sign in and allow access to Google Tasks. The command prints a
   refresh token: store it as `GOOGLE_REFRESH_TOKEN` (in 1Password, or `.env`). Treat it
   like a password.
6. `task-connect check` should now report `Google Tasks: signed in`. The task list
   (`GOOGLE_TASKLIST`, default `OpenProject`) is created on the first sync.

If the token stops working (`refresh token expired or revoked`), run `google-auth` again.

## Run it automatically

Pick one:

- **Keep it running:** `task-connect watch --interval 300` (syncs every 5 minutes).
- **cron** (Linux/macOS), every 10 minutes:
  `*/10 * * * * cd /path/to/task-connect && task-connect sync >> sync.log 2>&1`
- **GitHub Actions** (no computer needed): `.github/workflows/sync.yml` runs every 15
  minutes and loads every setting from 1Password at runtime (see below). Until it is set
  up, the workflow skips itself.

### GitHub Actions with 1Password

The workflow reads its settings from one 1Password item through a
[service account](https://developer.1password.com/docs/service-accounts/) and the official
`1password/load-secrets-action`. GitHub stores only the service account token.

1. In 1Password, create a service account with **read** access to the vault that holds the
   item (ideally a vault used only for this).
2. In the repository's *Settings → Secrets and variables → Actions*, add:
   - secret `OP_SERVICE_ACCOUNT_TOKEN`: the service account token
   - variable `OP_VAULT`: the vault name
   - variable `OP_ITEM`: the item name or ID
3. Give the item these fields. Labels must match exactly, and every field must exist and
   have a value (the load step fails on a missing one, and 1Password drops empty fields).
   For an optional setting you don't use, enter a placeholder starting with `LEAVE_`, such
   as `LEAVE_EMPTY`; the workflow treats it as not set.

   | Field | Section | Value |
   |---|---|---|
   | `OPENPROJECT_URL` | *(none)* | OpenProject address (the tailnet address when using Tailscale) |
   | `OPENPROJECT_API_KEY` | *(none)* | OpenProject API token |
   | `HABITICA_USER_ID` | *(none)* | Habitica User ID, or `LEAVE_…` if you don't use Habitica |
   | `HABITICA_API_TOKEN` | *(none)* | Habitica API Token, or `LEAVE_…` |
   | `GOOGLE_CLIENT_ID` | *(none)* | Google OAuth client ID, or `LEAVE_…` if you don't use Google Tasks |
   | `GOOGLE_CLIENT_SECRET` | *(none)* | Google OAuth client secret, or `LEAVE_…` |
   | `GOOGLE_REFRESH_TOKEN` | *(none)* | From `task-connect google-auth`, or `LEAVE_…` |
   | `TS_OAUTH_CLIENT_ID` | *(none)* | Tailscale OAuth client ID, or `LEAVE_…` to skip Tailscale |
   | `TS_OAUTH_SECRET` | *(none)* | Tailscale OAuth client secret, or `LEAVE_…` |
   | `OPENPROJECT_FILTERS` | `variables` | Filter JSON (see *Settings*), or `LEAVE_…` for the default |
   | `OPENPROJECT_DONE_STATUS` | `variables` | Done status, or `LEAVE_…` for `Closed` |
   | `LOG_TASK_TITLES` | `variables` | `true`/`false`, or `LEAVE_…` for `false` |
   | `OPENPROJECT_PROJECT` | `variables` | One project, or `LEAVE_…` for none (e.g. when using filters) |
   | `GOOGLE_TASKLIST` | `variables` | Google task list name, or `LEAVE_…` for `OpenProject` |

Your OpenProject instance must be reachable from the runner: either on the public internet,
or on your Tailscale network. For Tailscale, create an OAuth client (*Settings → OAuth
clients*, scope `auth_keys`, tag `tag:ci`) and fill in the two `TS_` fields. The workflow
then joins your tailnet as a temporary node for each run. Limit `tag:ci` in your Tailscale
access rules to the OpenProject host and port.

Every loaded value is masked as `***` in the run log, including plain settings. So a word
like `Closed` or `false` shows as `***` wherever it appears in the log.

Run logs of a public repository are public, so the workflow leaves work package titles out
of the log (it shows only `#id`) unless `LOG_TASK_TITLES` is `true`.

**Without 1Password:** store the values as GitHub secrets instead. In `sync.yml`, delete the
*Load settings from 1Password* step, set the guard step to check `OPENPROJECT_URL`, and give
the job an `env:` block such as:

```yaml
    env:
      OPENPROJECT_URL: ${{ secrets.OPENPROJECT_URL }}
      OPENPROJECT_API_KEY: ${{ secrets.OPENPROJECT_API_KEY }}
      HABITICA_USER_ID: ${{ secrets.HABITICA_USER_ID }}
      HABITICA_API_TOKEN: ${{ secrets.HABITICA_API_TOKEN }}
      TS_OAUTH_CLIENT_ID: ${{ secrets.TS_OAUTH_CLIENT_ID }}
      TS_OAUTH_SECRET: ${{ secrets.TS_OAUTH_SECRET }}
      OPENPROJECT_FILTERS: ${{ vars.OPENPROJECT_FILTERS }}
```

### Local runs with 1Password

With the [1Password CLI](https://developer.1password.com/docs/cli/), you don't need a
`.env` file holding secrets. Copy `.env.op.example` to `.env.op` (git-ignored), fill in your
vault and item, and run:

```bash
op run --env-file .env.op -- task-connect sync --dry-run
```

## Settings

All settings are environment variables (or lines in `.env`). See `.env.example` for details.
Set up at least one app: both Habitica values, and/or all three Google values. An empty
value, or one starting with `LEAVE_`, counts as not set.

| Variable | Default | Meaning |
|---|---|---|
| `OPENPROJECT_URL` | *required* | e.g. `https://yourcompany.openproject.com` |
| `OPENPROJECT_API_KEY` | *required* | OpenProject API token |
| `HABITICA_USER_ID` | *(optional)* | Habitica User ID |
| `HABITICA_API_TOKEN` | *(optional)* | Habitica API Token |
| `GOOGLE_CLIENT_ID` | *(optional)* | Google OAuth client ID (see *Google Tasks setup*) |
| `GOOGLE_CLIENT_SECRET` | *(optional)* | Google OAuth client secret |
| `GOOGLE_REFRESH_TOKEN` | *(optional)* | From `task-connect google-auth` |
| `GOOGLE_TASKLIST` | `OpenProject` | Google task list used for synced tasks |
| `OPENPROJECT_PROJECT` | all projects | Only sync this project (identifier or id) |
| `OPENPROJECT_DONE_STATUS` | `Closed` | Status set when you check the To-Do off |
| `OPENPROJECT_FILTERS` | assigned to me, open | OpenProject API filter JSON choosing what to sync |
| `PRIORITY_MAP` | Low→0.1, Normal→1, High→1.5, Immediate→2 | Priority → Habitica difficulty |
| `SCORE_ON_OPENPROJECT_CLOSE` | `true` | `false` deletes the To-Do instead of checking it off |
| `COMMENT_ON_CLOSE` | `true` | Comment on the work package when it is closed from a task app |
| `LOG_TASK_TITLES` | `true` (`false` in the GitHub Action) | Print work package titles in the log |
| `ALIAS_PREFIX` | `op` | Change if you link more than one OpenProject instance |

Example filter, only work packages assigned to you with a due date:

```
OPENPROJECT_FILTERS=[{"assignee":{"operator":"=","values":["me"]}},{"status":{"operator":"o","values":[]}},{"dueDate":{"operator":"*","values":[]}}]
```

Example filter, only projects 3 and 7 (by numeric project ID; leave `OPENPROJECT_PROJECT` empty):

```
OPENPROJECT_FILTERS=[{"assignee":{"operator":"=","values":["me"]}},{"status":{"operator":"o","values":[]}},{"project":{"operator":"=","values":["3","7"]}}]
```

To find a project's ID, open `https://<your OpenProject>/api/v3/projects` in your browser while
signed in: each project is listed with its `id` and `name`.

A filter replaces the default one completely, so keep the `assignee` and `status` parts unless
you mean to drop them. In the GitHub Action, put the JSON (without `OPENPROJECT_FILTERS=`) in a
repository variable named `OPENPROJECT_FILTERS`.

## Notes and limits

- If the OpenProject workflow does not allow moving a work package straight to the done
  status (for your role and type), closing fails with an error in the log, and the sync
  tries again next run. Pick an allowed status with `OPENPROJECT_DONE_STATUS`.
- Habitica allows about 30 API requests per minute. The tool waits and retries when it is
  rate limited, so a first sync with many work packages can take a minute or two.
- Changing the filter so that a work package no longer matches removes its To-Do. Run with
  `--dry-run` after changing filters.

## Development

```bash
uv sync --locked --extra dev
uv run pytest
```

After changing dependencies in `pyproject.toml`, run `uv lock` and commit `uv.lock`;
CI installs with `--locked` and fails if the lock file is out of date.
