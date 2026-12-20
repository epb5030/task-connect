# task-connect

Links your **OpenProject** work packages with **Habitica** To-Dos, in both directions.

| What happens | Result |
|---|---|
| A work package is assigned to you in OpenProject | A Habitica To-Do appears (title, link, description, due date, difficulty from priority) |
| You edit the work package (title, description, due date, priority) | The To-Do is updated |
| You check off the To-Do in Habitica | The work package is set to **Closed** (configurable) with a comment |
| The work package is closed in OpenProject | The To-Do is checked off, so you still earn XP and gold |
| The work package is deleted or reassigned to someone else | The To-Do is removed |
| A closed work package is reopened | A fresh To-Do is created |

Your own Habitica To-Dos are never touched: only To-Dos created by this tool are managed.

## How the link works

Each To-Do it creates gets a Habitica **alias** `op-<work package id>` (for example `op-123`).
That alias *is* the link, so there is no database or state file: you can run the tool from
anywhere (your PC, a server, a scheduled GitHub Action) and it picks up where it left off.

OpenProject is the source of truth for the task details. If you rename a linked To-Do in
Habitica, the next sync puts back the OpenProject title. Checking it off is the only change
that flows from Habitica to OpenProject.

## Setup

1. **Get your keys**
   - OpenProject: *Avatar → My account → Access tokens → API → + API token*.
     (An administrator may need to enable *Administration → API → Enable REST web service*.)
   - Habitica: *Settings → Site Data* (<https://habitica.com/user/settings/siteData>):
     copy **User ID** and **API Token**.

2. **Install** (Python 3.10+):

   ```bash
   git clone https://github.com/epb5030/task-connect.git
   cd task-connect
   uv sync --locked       # or: pip install .
   cp .env.example .env   # then fill in the four required values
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
   | `HABITICA_USER_ID` | *(none)* | Habitica User ID |
   | `HABITICA_API_TOKEN` | *(none)* | Habitica API Token |
   | `TS_OAUTH_CLIENT_ID` | *(none)* | Tailscale OAuth client ID, or `LEAVE_…` to skip Tailscale |
   | `TS_OAUTH_SECRET` | *(none)* | Tailscale OAuth client secret, or `LEAVE_…` |
   | `OPENPROJECT_FILTERS` | `variables` | Filter JSON (see *Settings*), or `LEAVE_…` for the default |
   | `OPENPROJECT_DONE_STATUS` | `variables` | Done status, or `LEAVE_…` for `Closed` |
   | `LOG_TASK_TITLES` | `variables` | `true`/`false`, or `LEAVE_…` for `false` |
   | `OPENPROJECT_PROJECT` | `variables` | One project, or `LEAVE_…` for none (e.g. when using filters) |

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

| Variable | Default | Meaning |
|---|---|---|
| `OPENPROJECT_URL` | *required* | e.g. `https://yourcompany.openproject.com` |
| `OPENPROJECT_API_KEY` | *required* | OpenProject API token |
| `HABITICA_USER_ID` | *required* | Habitica User ID |
| `HABITICA_API_TOKEN` | *required* | Habitica API Token |
| `OPENPROJECT_PROJECT` | all projects | Only sync this project (identifier or id) |
| `OPENPROJECT_DONE_STATUS` | `Closed` | Status set when you check the To-Do off |
| `OPENPROJECT_FILTERS` | assigned to me, open | OpenProject API filter JSON choosing what to sync |
| `PRIORITY_MAP` | Low→0.1, Normal→1, High→1.5, Immediate→2 | Priority → Habitica difficulty |
| `SCORE_ON_OPENPROJECT_CLOSE` | `true` | `false` deletes the To-Do instead of checking it off |
| `COMMENT_ON_CLOSE` | `true` | Comment on the work package when closed from Habitica |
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
