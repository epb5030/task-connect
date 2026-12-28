"""Apps that OpenProject work packages are synced to.

Each target keeps the link to its work package inside the task itself, so no
database is needed:

* Habitica: the To-Do's alias ``<prefix>-<id>`` (e.g. ``op-123``).
* Google Tasks: the first line of the task's notes, ``OpenProject #<id> …``, in a
  task list used only for this sync.

When a pair is finished, the link is "archived" (alias renamed, or the notes
marker changed) so that a reopened work package gets a fresh task instead of
being closed again.

With SYNC_CHILDREN, a work package's children are steps of its task, linked the
same way: a Habitica checklist item ends in ``[#<id>]``; a Google subtask's notes
start with ``OpenProject #<id>``. A finished step is unlinked (marker dropped or
changed), so a reopened child gets a fresh step.
"""

from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Callable
from zoneinfo import ZoneInfo

from .config import DIFFICULTIES
from .google_tasks import GoogleTasksClient
from .habitica import HabiticaClient
from .http import ApiError
from .openproject import WorkPackage

log = logging.getLogger(__name__)

MAX_NOTES_DESCRIPTION = 1500


@dataclass
class TaskFields:
    """What a work package looks like as a task, before each app's own field names."""

    title: str
    notes: str
    due: str | None  # YYYY-MM-DD
    priority: str | None


# With TWO_WAY_DUE_DATES the first notes line also records the due date as of the
# last sync ("· due 2026-12-30" or "· no due date"), so the next run can tell which
# side moved it. Without the marker the task app's date is never sent back.
_DUE_MARKER_RE = re.compile(r" · (?:due (\d{4}-\d{2}-\d{2})|(no due date))\s*$")
NO_MARKER = object()  # synced_due() result when the task has no marker


def task_fields(wp: WorkPackage, mark_due: bool = False) -> TaskFields:
    header = f"OpenProject #{wp.id}"
    if wp.project:
        header += f" · {wp.project}"
    if mark_due:
        header += f" · due {wp.due_date[:10]}" if wp.due_date else " · no due date"
    notes = f"{header}\n{wp.url}"
    description = wp.description.strip()
    if description:
        if len(description) > MAX_NOTES_DESCRIPTION:
            description = description[:MAX_NOTES_DESCRIPTION].rstrip() + "…"
        notes += f"\n\n{description}"
    if wp.comments_section:
        notes += f"\n\n{wp.comments_section}"  # always last: see comments_section()
    return TaskFields(title=wp.subject, notes=notes, due=wp.due_date, priority=wp.priority)


# SYNC_COMMENTS: the last part of the notes, from this line on. The time is the work
# package's updatedAt when its comments were read, so an unchanged one isn't read again.
_COMMENTS_RE = re.compile(r"^--- Comments · checked (\S+) ---$", re.M)
MAX_COMMENT = 300


def comments_section(notes: str | None) -> tuple[str | None, str | None]:
    """The comments part of the notes and its checked time, or (None, None)."""
    m = _COMMENTS_RE.search(notes or "")
    if not m:
        return None, None
    return (notes or "")[m.start():].rstrip(), m.group(1)


def render_comments(mode: str, checked: str, comments: list, since_reply: bool = False) -> str:
    """The comments part of the notes, from the comments of other people (oldest first).

    For "count", comments are those since your own last comment (since_reply=True)."""
    lines = [f"--- Comments · checked {checked} ---"]
    if mode == "latest":
        if comments:
            c = comments[-1]
            text = " ".join(c.text.split())
            if len(text) > MAX_COMMENT:
                text = text[:MAX_COMMENT].rstrip() + "…"
            lines.append(f"{c.user_name}, {c.created_at[:10]}: {text}")
            if len(comments) > 1:
                lines.append(f"({len(comments) - 1} earlier comment{'s' if len(comments) > 2 else ''} in OpenProject)")
        else:
            lines.append("No comments from others yet.")
    else:  # count
        n = len(comments)
        since = "since your last comment" if since_reply else "so far"
        lines.append(f"{n or 'No'} comment{'' if n == 1 else 's'} from others {since}.")
    return "\n".join(lines)


def synced_due(notes: str | None):
    """The due date recorded at the last sync: a date string, None (no date), or NO_MARKER."""
    first_line = (notes or "").split("\n", 1)[0]
    m = _DUE_MARKER_RE.search(first_line)
    if not m:
        return NO_MARKER
    return m.group(1)  # None when it says "no due date"


class Target:
    """Interface the sync engine uses. Tasks are plain dicts from each app's API."""

    name: str = ""
    # Record the synced due date in the notes (TWO_WAY_DUE_DATES); set by the caller.
    mark_due: bool = False

    def task_due(self, task: dict) -> str | None:
        """The task's due date as YYYY-MM-DD, or None."""
        raise NotImplementedError

    def task_synced_due(self, task: dict):
        """See synced_due()."""
        return synced_due(task.get("notes"))

    def task_notes(self, task: dict) -> str:
        return task.get("notes") or ""

    def linked_tasks(self) -> tuple[dict[int, dict], dict[int, dict]]:
        """Linked tasks by work package id: (open tasks, completed tasks)."""
        raise NotImplementedError

    def create(self, wp: WorkPackage) -> dict | None:
        """Create a task. Returns an already completed linked task if one turns up."""
        raise NotImplementedError

    def task_started(self, task: dict) -> bool:
        """Whether you have started the task (OPENPROJECT_IN_PROGRESS_STATUS)."""
        return False

    def changes(self, task: dict, wp: WorkPackage) -> dict:
        """Fields that differ from the work package (app field names)."""
        raise NotImplementedError

    # -- steps (SYNC_CHILDREN): a child work package shown inside its parent's task
    def steps(self, task: dict) -> dict[int, dict]:
        """The task's linked steps by child work package id."""
        return {}

    def step_done(self, step: dict) -> bool:
        raise NotImplementedError

    def step_renamed(self, step: dict, child: WorkPackage) -> bool:
        raise NotImplementedError

    def add_step(self, task: dict, child: WorkPackage) -> None:
        raise NotImplementedError

    def rename_step(self, task: dict, step: dict, child: WorkPackage) -> None:
        raise NotImplementedError

    def tick_step(self, task: dict, step: dict) -> None:
        """Mark the step done (its child closed in OpenProject), and unlink it."""
        raise NotImplementedError

    def unlink_step(self, task: dict, step: dict) -> None:
        """Keep a finished step but stop linking it to its child."""
        raise NotImplementedError

    def remove_step(self, task: dict, step: dict) -> None:
        raise NotImplementedError

    def update(self, task: dict, changes: dict) -> None:
        raise NotImplementedError

    def complete(self, task: dict) -> str:
        """Mark done because the work package closed, and unlink. Returns 'completed' or 'removed'."""
        raise NotImplementedError

    def archive(self, task: dict) -> None:
        """Unlink a task the user already completed."""
        raise NotImplementedError

    def delete(self, task: dict) -> None:
        raise NotImplementedError

    def check(self, show_names: bool = True) -> str:
        """Verify access; returns a line for `task-connect check`.

        With show_names=False the line holds no personal details (for public logs)."""
        raise NotImplementedError


# ---------------------------------------------------------------- Habitica
_STEP_RE = re.compile(r"^(.*?)\s*\[#(\d+)\]\s*$")


def step_text(child: WorkPackage) -> str:
    return f"{child.subject} [#{child.id}]"


class HabiticaTarget(Target):
    name = "Habitica"

    def __init__(
        self,
        client: HabiticaClient,
        alias_prefix: str = "op",
        priority_map: dict | None = None,
        score_on_close: bool = True,
        overdue_difficulty: tuple | None = None,
        tz: str = "UTC",
        today: Callable[[], date] | None = None,
    ):
        self.client = client
        self.alias_prefix = alias_prefix
        self.priority_map = priority_map or {}
        self.score_on_close = score_on_close
        self.overdue_difficulty = overdue_difficulty  # see config.parse_overdue_difficulty
        self._today = today or (lambda: datetime.now(ZoneInfo(tz)).date())
        self._alias_re = re.compile(rf"^{re.escape(alias_prefix)}-(\d+)$")

    def alias_for(self, wp_id: int) -> str:
        return f"{self.alias_prefix}-{wp_id}"

    def linked_id(self, task: dict) -> int | None:
        m = self._alias_re.match(task.get("alias") or "")
        return int(m.group(1)) if m else None

    def linked_tasks(self):
        active: dict[int, dict] = {}
        for task in self.client.todos():
            wp_id = self.linked_id(task)
            if wp_id is not None:
                active[wp_id] = task
        completed: dict[int, dict] = {}
        for task in self.client.completed_todos():
            wp_id = self.linked_id(task)
            if wp_id is not None and wp_id not in active:
                completed[wp_id] = task
        return active, completed

    def task_started(self, task):
        return any(item.get("completed") for item in task.get("checklist") or [])

    def task_due(self, task):
        return habitica_day(task.get("date"))

    def fields(self, wp: WorkPackage) -> dict:
        f = task_fields(wp, self.mark_due)
        return {
            "text": f.title,
            "notes": f.notes,
            "date": f.due,
            "priority": self.difficulty(wp),
        }

    def difficulty(self, wp: WorkPackage) -> float:
        """The difficulty from PRIORITY_MAP, raised while the work package is overdue."""
        base = float(self.priority_map.get((wp.priority or "").lower(), 1))
        if self.overdue_difficulty is None or not wp.due_date:
            return base
        try:
            due = date.fromisoformat(wp.due_date[:10])
        except ValueError:
            return base
        if due >= self._today():  # due today is not overdue yet
            return base
        return overdue_difficulty(base, self.overdue_difficulty)

    def create(self, wp):
        fields = {**self.fields(wp), "alias": self.alias_for(wp.id)}
        if not fields["date"]:
            del fields["date"]
        if wp.children:
            fields["checklist"] = [{"text": step_text(c)} for c in wp.children]
        try:
            self.client.create_todo(**fields)
            return None
        except ApiError as e:
            # The alias may still belong to an older To-Do that is not in the
            # "recently completed" list Habitica returns. Look it up directly.
            existing = self.client.get_task(fields["alias"]) if e.status == 400 else None
            if existing is None:
                raise
            if existing.get("completed"):
                return existing
            changes = self.changes(existing, wp)
            if changes:
                self.update(existing, changes)
            return None

    def changes(self, task, wp):
        wanted = self.fields(wp)
        changes = {}
        for key, value in wanted.items():
            current = task.get(key)
            if key == "date":
                current, value = habitica_day(current), (value or "")[:10] or None
            elif key == "priority":
                current = float(current) if current is not None else None
                value = float(value)
            else:
                current, value = (current or "").strip(), (value or "").strip()
            if current != value:
                changes[key] = wanted[key]
        return changes

    def update(self, task, changes):
        self.client.update_task(task["id"], **changes)

    def steps(self, task):
        found = {}
        for item in task.get("checklist") or []:
            m = _STEP_RE.match(item.get("text") or "")
            if m:
                found[int(m.group(2))] = item
        return found

    def step_done(self, step):
        return bool(step.get("completed"))

    def step_renamed(self, step, child):
        return (step.get("text") or "").strip() != step_text(child)

    def add_step(self, task, child):
        self.client.add_checklist_item(task["id"], step_text(child))

    def rename_step(self, task, step, child):
        self.client.update_checklist_item(task["id"], step["id"], step_text(child))

    def tick_step(self, task, step):
        self.client.score_checklist_item(task["id"], step["id"])  # toggles: it was not ticked
        self.unlink_step(task, step)

    def unlink_step(self, task, step):
        m = _STEP_RE.match(step.get("text") or "")
        self.client.update_checklist_item(task["id"], step["id"], m.group(1) if m else step.get("text", ""))

    def remove_step(self, task, step):
        self.client.delete_checklist_item(task["id"], step["id"])

    def complete(self, task):
        if self.score_on_close:
            self.client.score_up(task["id"])  # you still earn XP and gold
            self.archive(task)
            return "completed"
        self.client.delete_task(task["id"])
        return "removed"

    def archive(self, task):
        alias = f"{task['alias']}-done-{int(time.time())}"
        try:
            self.client.update_task(task["id"], alias=alias)
        except ApiError as e:
            log.warning("Could not rename alias of Habitica To-Do %s: %s", task["id"], e)

    def delete(self, task):
        self.client.delete_task(task["id"])

    def check(self, show_names=True):
        user = self.client.me()
        if not show_names:
            return "Habitica: signed in"
        return f"Habitica: signed in as {(user.get('profile') or {}).get('name') or '?'}"


def overdue_difficulty(base: float, setting: tuple) -> float:
    """Raise a difficulty for an overdue To-Do; never lower it."""
    kind, value = setting
    if kind == "set":
        return max(base, value)
    # Steps up from the difficulty at or below base (PRIORITY_MAP may hold other values).
    index = max((i for i, d in enumerate(DIFFICULTIES) if d <= base), default=0)
    return max(base, DIFFICULTIES[min(index + value, len(DIFFICULTIES) - 1)])


def habitica_day(value: str | None) -> str | None:
    """Habitica's due date as YYYY-MM-DD.

    Habitica stores a timestamp. A date picked in the Habitica app is midnight in your
    time zone, written in UTC (e.g. 30 Dec in Berlin is 2026-12-29T23:00:00Z), so round
    to the nearest UTC midnight. That is right for UTC-11 to UTC+11, and leaves the
    plain dates this tool writes (midnight UTC) unchanged."""
    if not value:
        return None
    if len(value) <= 10:
        return value
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
        # Round in UTC whatever offset the timestamp carries; no offset counts as UTC.
        stamp = stamp.astimezone(timezone.utc) if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)
    except ValueError:
        return value[:10]
    day = stamp.date()
    if stamp.hour >= 12:
        day += timedelta(days=1)
    return day.isoformat()


# ------------------------------------------------------------ Google Tasks
DONE_MARKER = "[done] "
_LINK_RE = re.compile(r"^OpenProject #(\d+)(?=\s|·|$)")


class GoogleTasksTarget(Target):
    name = "Google Tasks"

    def __init__(self, client: GoogleTasksClient, list_title: str = "OpenProject"):
        self.client = client
        self.list_title = list_title
        self._list_id: str | None = None
        self._has_done_subtask: set[str] = set()  # ids of tasks with a completed subtask
        self._steps: dict[str, dict[int, dict]] = {}  # task id -> linked subtasks by child id

    def list_id(self, create: bool = True) -> str | None:
        if self._list_id is None:
            found = self.client.find_list(self.list_title)
            if found is None and create:
                log.info("Creating Google task list %r", self.list_title)
                found = self.client.create_list(self.list_title)
            self._list_id = found["id"] if found else None
        return self._list_id

    @staticmethod
    def linked_id(task: dict) -> int | None:
        if task.get("deleted"):
            return None
        m = _LINK_RE.match(task.get("notes") or "")
        return int(m.group(1)) if m else None

    def linked_tasks(self):
        list_id = self.list_id(create=False)
        if list_id is None:  # list not created yet: nothing is linked
            return {}, {}
        active: dict[int, dict] = {}
        completed: dict[int, dict] = {}
        for task in self.client.tasks(list_id):
            if task.get("parent"):
                if task.get("deleted"):
                    continue
                if task.get("status") == "completed":
                    self._has_done_subtask.add(task["parent"])
                child_id = self.linked_id(task)
                if child_id is not None:  # a step: never a task of its own
                    self._steps.setdefault(task["parent"], {})[child_id] = task
                continue
            wp_id = self.linked_id(task)
            if wp_id is None:
                continue
            if task.get("status") == "completed":
                completed.setdefault(wp_id, task)
            else:
                active[wp_id] = task
        return active, {k: v for k, v in completed.items() if k not in active}

    def task_started(self, task):
        return task.get("id") in self._has_done_subtask

    def task_due(self, task):
        return (task.get("due") or "")[:10] or None

    def fields(self, wp: WorkPackage) -> dict:
        f = task_fields(wp, self.mark_due)
        # Google keeps only the date of `due`; it must still be sent as RFC 3339.
        return {
            "title": f.title,
            "notes": f.notes,
            "due": f"{f.due}T00:00:00.000Z" if f.due else None,
        }

    def create(self, wp):
        fields = self.fields(wp)
        if not fields["due"]:
            del fields["due"]
        created = self.client.insert_task(self.list_id(), **fields)
        # Google puts a new subtask first, so add them last to first to keep OpenProject's order.
        for child in reversed(wp.children):
            self.add_step(created, child)
        return None

    def changes(self, task, wp):
        wanted = self.fields(wp)
        changes = {}
        for key, value in wanted.items():
            current = task.get(key)
            if key == "due":
                same = (current or "")[:10] == (value or "")[:10]
            else:
                same = (current or "").strip() == (value or "").strip()
            if not same:
                changes[key] = value
        return changes

    def update(self, task, changes):
        self.client.patch_task(self.list_id(), task["id"], **changes)

    def steps(self, task):
        return self._steps.get(task.get("id"), {})

    def step_done(self, step):
        return step.get("status") == "completed"

    def step_renamed(self, step, child):
        return (step.get("title") or "").strip() != child.subject.strip()

    def add_step(self, task, child):
        self.client.insert_task(
            self.list_id(), parent=task["id"], title=child.subject,
            notes=f"OpenProject #{child.id}\n{child.url}",
        )

    def rename_step(self, task, step, child):
        self.client.patch_task(self.list_id(), step["id"], title=child.subject)

    def tick_step(self, task, step):
        self.client.patch_task(
            self.list_id(), step["id"], status="completed", notes=self._archived_notes(step)
        )

    def unlink_step(self, task, step):
        self.client.patch_task(self.list_id(), step["id"], notes=self._archived_notes(step))

    def remove_step(self, task, step):
        self.client.delete_task(self.list_id(), step["id"])

    def complete(self, task):
        self.client.patch_task(
            self.list_id(), task["id"], status="completed", notes=self._archived_notes(task)
        )
        return "completed"

    def archive(self, task):
        try:
            self.client.patch_task(self.list_id(), task["id"], notes=self._archived_notes(task))
        except ApiError as e:
            log.warning("Could not unlink Google task %s: %s", task["id"], e)

    def delete(self, task):
        self.client.delete_task(self.list_id(), task["id"])

    def check(self, show_names=True):
        found = self.client.find_list(self.list_title)
        name = f" {self.list_title!r}" if show_names else ""
        if found:
            return f"Google Tasks: signed in; task list{name} found"
        return f"Google Tasks: signed in; task list{name} will be created on first sync"

    @staticmethod
    def _archived_notes(task: dict) -> str:
        return DONE_MARKER + (task.get("notes") or "")
