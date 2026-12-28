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
next sync puts back the OpenProject title. Completing it is the main change that flows back
to OpenProject. Starting it can too (see [Started tasks](#started-tasks)), and so can its
due date if you turn on [two-way due dates](#two-way-due-dates), and its steps if you turn
on [child work packages as steps](#child-work-packages-as-steps).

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

If the sign-in stops working, see [When a sign-in stops working](#when-a-sign-in-stops-working).

## Run it automatically

Pick one:

- **Keep it running:** `task-connect watch --interval 300` (syncs every 5 minutes).
  Ctrl+C or SIGTERM lets the sync in progress finish, then stops; press Ctrl+C again to stop at once.
- **Docker** on your own server: see [Run with Docker](#run-with-docker).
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
3. Give the item these fields, with labels exactly as shown. Only the two **required**
   fields must exist; add the optional ones you use and leave out the rest. (A value
   starting with `LEAVE_`, such as `LEAVE_EMPTY`, also counts as not set.) You need at
   least one app: both Habitica fields, and/or all three Google fields.

   | Field | Section | Value |
   |---|---|---|
   | `OPENPROJECT_URL` | *(none)* | **Required.** OpenProject address (the tailnet address when using Tailscale) |
   | `OPENPROJECT_API_KEY` | *(none)* | **Required.** OpenProject API token |
   | `HABITICA_USER_ID` | *(none)* | Habitica User ID |
   | `HABITICA_API_TOKEN` | *(none)* | Habitica API Token |
   | `GOOGLE_CLIENT_ID` | *(none)* | Google OAuth client ID |
   | `GOOGLE_CLIENT_SECRET` | *(none)* | Google OAuth client secret |
   | `GOOGLE_REFRESH_TOKEN` | *(none)* | From `task-connect google-auth` |
   | `TS_OAUTH_CLIENT_ID` | *(none)* | Tailscale OAuth client ID; without it, Tailscale is skipped |
   | `TS_OAUTH_SECRET` | *(none)* | Tailscale OAuth client secret |
   | `OPENPROJECT_FILTERS` | `variables` | Filter JSON (see *Settings*); default: assigned to me, open |
   | `OPENPROJECT_DONE_STATUS` | `variables` | Done status; default `Closed` |
   | `OPENPROJECT_IN_PROGRESS_STATUS` | `variables` | In-progress status, e.g. `In progress`; default off |
   | `LOG_TASK_TITLES` | `variables` | `true`/`false`; default `false` |
   | `OPENPROJECT_PROJECT` | `variables` | One project; default: all projects |
   | `GOOGLE_TASKLIST` | `variables` | Google task list name; default `OpenProject` |
   | `MAX_REMOVALS` | `variables` | Safety brake limit; default `10` |
   | `MAX_REMOVAL_PERCENT` | `variables` | Safety brake limit; default `30` |
   | `TWO_WAY_DUE_DATES` | `variables` | `true`/`false`; default `false` |
   | `SYNC_CHILDREN` | `variables` | `true`/`false`; default `false` |
   | `SYNC_COMMENTS` | `variables` | `off`, `latest` or `count`; default `off` |
   | `OVERDUE_DIFFICULTY` | `variables` | e.g. `hard` or `+1`; default off |
   | `TZ` | `variables` | e.g. `Europe/Berlin`; default `UTC` |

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

### Run with Docker

Running task-connect on your own server, for example next to a self-hosted OpenProject,
needs no Tailscale, syncs more often than the GitHub Action, and keeps its logs off the
public internet (so task titles are logged; `LOG_TASK_TITLES` defaults to `true`).

The image is published to GitHub Container Registry for `linux/amd64` and `linux/arm64`
(so a Raspberry Pi works too):

| Image | Contents |
|---|---|
| `ghcr.io/epb5030/task-connect:latest` | task-connect; settings from environment variables |
| `ghcr.io/epb5030/task-connect:op` | the same plus the 1Password CLI; settings from 1Password |

Version tags such as `1.2.3` and `1.2.3-op` are published for each release. The images hold
code only: no settings or secrets are built in. They run as a non-root user.

**With a `.env` file:**

```bash
cp .env.example .env          # fill in your settings
docker run --rm --env-file .env ghcr.io/epb5030/task-connect check
docker compose up -d          # runs `watch` every 5 minutes, restarts with the server
docker compose logs -f
```

**With 1Password** (the service account token is then the only secret on the server):

```bash
cp .env.op.example .env.op    # fill in <vault> and <item>; delete lines for fields you don't have
export OP_SERVICE_ACCOUNT_TOKEN=ops_...
docker run --rm --env-file .env.op -e OP_SERVICE_ACCOUNT_TOKEN ghcr.io/epb5030/task-connect:op check
docker compose -f docker-compose.op.yml up -d
```

Docker reads these env files itself: write each value on one line, without quotes
(Docker would keep the quotes as part of the value).

`.env.op` holds only `op://` references. `op run` inside the container resolves them when it
starts, so no setting is written to disk.

Other commands work the same way: append them to `docker run … <image>`, for example
`sync --dry-run`, or set `command:` in the compose file (default `watch --interval 300`).
Sign in to Google with `task-connect google-auth` on a computer with a browser, not in the
container.

- **Stopping:** `docker stop` lets the sync in progress finish, then exits. The compose
  files allow 60 seconds for that.
- **Health check:** the container reports *unhealthy* when no sync has finished without
  errors for three intervals (for example, an expired Google sign-in or OpenProject down).
  `docker ps` shows the status; `docker exec <container> task-connect health` explains it.
  A run with errors counts as failed, including one task that keeps failing, or a tripped
  [safety brake](#safety-brake).
- **Data:** the compose files mount a volume at `/data`, reserved for a future sync
  database. task-connect keeps no state there yet.
- **Build it yourself:** `docker build -t task-connect .`, or
  `docker build --target op -t task-connect:op .` for the 1Password variant.

The GitHub Action keeps working as before; you can use either, but running both at once
means two syncs racing each other, so pick one.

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
| `OPENPROJECT_IN_PROGRESS_STATUS` | *(off)* | Status set when you start a task, e.g. `In progress` (see *Started tasks*) |
| `OPENPROJECT_FILTERS` | assigned to me, open | OpenProject API filter JSON choosing what to sync |
| `PRIORITY_MAP` | Low→0.1, Normal→1, High→1.5, Immediate→2 | Priority → Habitica difficulty |
| `OVERDUE_DIFFICULTY` | *(off)* | Raise the Habitica difficulty of overdue To-Dos: `2` or `hard`, or `+1` for one step up (see *Overdue tasks*) |
| `TZ` | `UTC` | Time zone that decides which day is today for overdue tasks, e.g. `Europe/Berlin` |
| `SCORE_ON_OPENPROJECT_CLOSE` | `true` | `false` deletes the To-Do instead of checking it off |
| `COMMENT_ON_CLOSE` | `true` | Comment on the work package when it is closed, or its due date moved, from a task app |
| `TWO_WAY_DUE_DATES` | `false` | Copy a due date moved in a task app to the work package (see *Two-way due dates*) |
| `SYNC_COMMENTS` | `off` | Show other people's comments in the task notes: `latest` or `count` (see *Comments in the notes*) |
| `SYNC_CHILDREN` | `false` | Show child work packages as steps of their parent's task (see *Child work packages as steps*) |
| `LOG_TASK_TITLES` | `true` (`false` in the GitHub Action) | Print work package titles in the log, and names in `check` |
| `MAX_REMOVALS` | `10` | Safety brake: most work packages whose tasks one run may remove |
| `MAX_REMOVAL_PERCENT` | `30` | Safety brake: most share of linked work packages one run may remove (from 3 removals on) |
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

### Started tasks

With `OPENPROJECT_IN_PROGRESS_STATUS` set (for example `In progress`), starting a task in
your app moves its work package to that status, so your team sees you've started without
you opening OpenProject.

- **Started** means: in Habitica, at least one item of the To-Do's checklist is ticked; in
  Google Tasks, at least one subtask of the task is completed.
- **Only forward:** a work package moves only while it is in OpenProject's default status
  for new work packages (usually `New`). One that is already further along, or closed, is
  never touched.
- **Once:** the work package gets the comment "Started in Habitica (synced by
  task-connect)." That comment is the record: if someone later sets the work package back
  to `New`, it stays there.
- **OpenProject refuses the status** (its workflow may not allow `New → In progress` for
  your role or type): the run reports an error once, and the comment says the status could
  not be set. It is not tried again.
- `task-connect check` confirms the status exists.

Checking for that comment takes one extra request per run, and only for a work package that
is still `New` with a started task.

### Two-way due dates

By default OpenProject's due date always wins: move the date in Habitica or Google Tasks,
and the next sync puts it back. With `TWO_WAY_DUE_DATES=true`, a date you move (or add, or
clear) in a task app is copied to the work package instead, and from there to your other
app in the same run. Titles and descriptions still come only from OpenProject.

To tell which side moved the date, the first line of each task's notes also records the
date of the last sync: `OpenProject #123 · Website · due 2026-12-30` (or `· no due date`).
Leave that line as it is.

- **Moved only in the task app:** the work package gets the new date, and a comment such as
  "Due date moved to 2026-12-30 in Habitica" (unless `COMMENT_ON_CLOSE=false`).
- **Moved only in OpenProject:** the tasks are updated, as without the option.
- **Moved in OpenProject and in an app, or to different dates in two apps:** OpenProject
  wins, and the log says so.
- **OpenProject refuses the date** (for example, it is before the start date, or you may
  not edit the work package): the run reports an error, the tasks get OpenProject's date
  back, and it is not retried.
- **Tasks without the date in their first line** (created before you turned this on, or
  with that line edited): OpenProject wins once, and the line is added for next time.

Habitica stores a due date as a time. A date picked in the Habitica app is read as the day
it shows in time zones from UTC−11 to UTC+11.

### Overdue tasks

With `OVERDUE_DIFFICULTY` set, a To-Do whose work package is past its due date gets a higher
Habitica difficulty, so finishing it is worth more and it stands out in your list.

- **The value:** a difficulty, `0.1`/`trivial`, `1`/`easy`, `1.5`/`medium` or `2`/`hard`,
  or steps up from the difficulty `PRIORITY_MAP` gives it: `+1`, `+2` or `+3` (capped at
  hard). It is never lowered: with `OVERDUE_DIFFICULTY=easy`, a `High` work package stays
  medium.
- **Overdue** means the due date is before today. A task due today is not overdue yet.
  Today is the date in `TZ` (default `UTC`); set it to your own time zone, such as
  `TZ=Europe/Berlin`, or tasks turn overdue at midnight UTC instead of yours.
- **Back to normal:** when the due date moves into the future again, the next run sets the
  difficulty from `PRIORITY_MAP` again. When the work package closes, its To-Do is finished
  as usual.
- It needs no extra API requests. It only changes what the existing update compares, so a
  To-Do changes difficulty on the first run after midnight.
- **Google Tasks** has no difficulty (and its API has no star), so nothing changes there.
  Google already shows overdue dates in red.

Habitica also turns a To-Do redder on its own the longer it stays undone. This comes on top
of that.

### Comments in the notes

With `SYNC_COMMENTS` set, the end of each task's notes shows what other people wrote on the
work package, so you see it in Habitica or Google Tasks without opening OpenProject:

```
--- Comments · checked 2026-12-22T08:00:00Z ---
Sam Roe, 2026-12-21: Can you check the logo on the landing page?
(2 earlier comments in OpenProject)
```

- `latest`: the newest comment by someone else (who, which day, the first 300 characters).
- `count`: just a line such as `2 comments from others since your last comment.`
- **Only other people's comments.** Your own are skipped, and so are the comments
  task-connect writes ("Completed in Habitica (synced by task-connect).").
- **Leave the `--- Comments` line as it is.** The time in it is when the work package last
  changed, as of the last check. A work package that hasn't changed since isn't asked for
  its comments again, so this costs one OpenProject request per run only for work packages
  that changed (a new comment changes the work package), plus one per run to read your
  own user.
- If reading the comments fails, the run logs a warning and keeps the notes as they were.
- **Comment text is never written to the log**, even with `LOG_TASK_TITLES=true`. Only
  the number of comments is.
- Turning it off again removes the section on the next run.

### Child work packages as steps

With `SYNC_CHILDREN=true`, the children of a work package (its subtasks in OpenProject)
become the steps of its task:

- **Habitica:** checklist items on the To-Do, such as `Write tests [#124]`. The `[#124]`
  links the item to its child work package; leave it in.
- **Google Tasks:** subtasks, linked by the first line of their notes, `OpenProject #124`.

What happens:

- **Tick a step** in either app: the child work package is set to `OPENPROJECT_DONE_STATUS`
  (with a "Completed in Habitica" comment, unless `COMMENT_ON_CLOSE=false`), and the step is
  ticked in your other app in the same run.
- **Close the child** in OpenProject: its step is ticked.
- **Add, rename or remove a child** in OpenProject: the steps follow. Only open children are
  added; a child that is already closed doesn't get a step.
- **A finished step is unlinked:** the `[#124]` is dropped (Habitica) or the notes line
  becomes `[done] OpenProject #124` (Google). If the child is reopened later, it gets a new
  step.
- **Steps you add yourself** (without the marker) are never touched.
- **A child that is also on your own list** (assigned to you and matching the filter) is
  shown only as a step, not as a task of its own. If it already had its own task, that task
  is deleted; the safety brake doesn't count these.
- **One level only:** the children of a step are ignored, unless they are on your own list,
  where they get a task of their own.
- Children are shown whoever they are assigned to, and from any project.

Reading the children costs one extra OpenProject request per run (per 50 work packages). If
that request fails, the run reports it and leaves all steps as they are.

With [Started tasks](#started-tasks) on, a ticked step also counts as starting the task.
In Habitica you earn nothing for ticking a checklist item on its own; ticked items only add
to the reward when you complete the To-Do.

## When a sign-in stops working

If an app rejects its sign-in, the sync reports it **once**, skips that app for the rest of
the run, and keeps syncing the others. The run then fails (in the GitHub Action, GitHub emails
you). The message says what to fix:

- **Google** (`the Google sign-in has expired or was revoked`): run `task-connect google-auth`
  on your own computer and store the new refresh token as `GOOGLE_REFRESH_TOKEN`. If this
  happens about a week after you signed in, your Google OAuth app is still in **Testing**
  mode, where Google expires sign-ins after 7 days: publish it (*Google Tasks setup*, step 3)
  first, then sign in again.
- **Habitica** or **OpenProject**: the API token or user ID was rejected; check the values.

The GitHub Action also runs `task-connect check` **every Monday** (06:41 UTC), which signs in
to every app and fails if any sign-in is broken, so you hear about it even in weeks with
nothing to sync. You can run it any time: *Run workflow* → **What to run** → `check`. With
`LOG_TASK_TITLES` off (the Action default), `check` only says whether each sign-in works and
leaves out your names and the OpenProject address.

## Safety brake

Tasks are removed when their work package is deleted or **no longer matches the filter**. So
a mistyped `OPENPROJECT_FILTERS` or `OPENPROJECT_PROJECT` could make every linked task look
unmatched. To stop that from wiping your task apps, each run first works out what it would
remove, and **stops without changing anything** when any of these is true:

- it would remove the tasks of more than `MAX_REMOVALS` work packages (default 10);
- it would remove more than `MAX_REMOVAL_PERCENT` of the linked work packages (default 30%,
  counted from 3 removals on, so removing 1 of 2 is fine);
- OpenProject returned **no** open work packages, but tasks would be removed.

Work packages that were **closed** don't count: their tasks are completed, not removed. A
work package counts once, however many apps it is in.

**When it stops a run** (exit code 3, and the GitHub Action fails, so GitHub emails you):

1. Check your filter, project and OpenProject access, and run `task-connect sync --dry-run`
   to see what it would do.
2. If the removals are what you want (you changed the filter on purpose), run once with
   `task-connect sync --allow-mass-removal`, or in the Action: *Run workflow* → tick
   **Override the safety brake**. `watch` never overrides it.
3. To change the limits for good, set `MAX_REMOVALS` / `MAX_REMOVAL_PERCENT`.

## Notes and limits

- If the OpenProject workflow does not allow moving a work package straight to the done
  status (for your role and type), closing fails with an error in the log, and the sync
  tries again next run. Pick an allowed status with `OPENPROJECT_DONE_STATUS`.
- Habitica allows about 30 API requests per minute. The tool waits and retries when it is
  rate limited, so a first sync with many work packages can take a minute or two.

## Development

```bash
uv sync --locked --extra dev
uv run pytest
```

After changing dependencies in `pyproject.toml`, run `uv lock` and commit `uv.lock`;
CI installs with `--locked` and fails if the lock file is out of date.
