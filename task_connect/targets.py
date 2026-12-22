"""Apps that OpenProject work packages are synced to.

Each target keeps the link to its work package inside the task itself, so no
database is needed:

* Habitica: the To-Do's alias ``<prefix>-<id>`` (e.g. ``op-123``).
* Google Tasks: the first line of the task's notes, ``OpenProject #<id> …``, in a
  task list used only for this sync.

When a pair is finished, the link is "archived" (alias renamed, or the notes
marker changed) so that a reopened work package gets a fresh task instead of
being closed again.
"""

from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass

from .google_tasks import GoogleTasksClient
from .habitica import HabiticaClient
from .http import ApiError, SignInError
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


def task_fields(wp: WorkPackage) -> TaskFields:
    header = f"OpenProject #{wp.id}"
    if wp.project:
        header += f" · {wp.project}"
    notes = f"{header}\n{wp.url}"
    description = wp.description.strip()
    if description:
        if len(description) > MAX_NOTES_DESCRIPTION:
            description = description[:MAX_NOTES_DESCRIPTION].rstrip() + "…"
        notes += f"\n\n{description}"
    return TaskFields(title=wp.subject, notes=notes, due=wp.due_date, priority=wp.priority)


class Target:
    """Interface the sync engine uses. Tasks are plain dicts from each app's API."""

    name: str = ""

    def linked_tasks(self) -> tuple[dict[int, dict], dict[int, dict]]:
        """Linked tasks by work package id: (open tasks, completed tasks)."""
        raise NotImplementedError

    def create(self, wp: WorkPackage) -> dict | None:
        """Create a task. Returns an already completed linked task if one turns up."""
        raise NotImplementedError

    def changes(self, task: dict, wp: WorkPackage) -> dict:
        """Fields that differ from the work package (app field names)."""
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
class HabiticaTarget(Target):
    name = "Habitica"

    def __init__(
        self,
        client: HabiticaClient,
        alias_prefix: str = "op",
        priority_map: dict | None = None,
        score_on_close: bool = True,
        project_tags: bool = True,
        tag_prefix: str = "OP:",
        log_names: bool = True,
    ):
        self.client = client
        self.alias_prefix = alias_prefix
        self.priority_map = priority_map or {}
        self.score_on_close = score_on_close
        self.project_tags = project_tags
        self.tag_prefix = tag_prefix
        self.log_names = log_names
        self._alias_re = re.compile(rf"^{re.escape(alias_prefix)}-(\d+)$")
        self._tags: dict[str, str] | None = None  # tag name -> id, loaded once per run
        self._tag_names: dict[str, str] = {}  # tag id -> name

    # -- project tags ------------------------------------------------------
    # Each To-Do carries one tag "<prefix> <project>", e.g. "OP: Website relaunch".
    # Tags starting with the prefix are managed here; any other tag is never touched.

    def tag_name(self, wp: WorkPackage) -> str | None:
        if not (self.project_tags and wp.project):
            return None
        return f"{self.tag_prefix} {wp.project.strip()}"

    def _is_managed(self, name: str) -> bool:
        return name.startswith(f"{self.tag_prefix} ")

    def _load_tags(self) -> dict[str, str]:
        """Your Habitica tags by name. One request per run, and only once a tag is needed."""
        if self._tags is None:
            try:
                tags = self.client.tags()
            except SignInError:
                raise
            except ApiError as e:
                # Don't let tags hold up the sync: skip them this run, try again next run.
                log.warning("Habitica: could not load tags, skipping project tags this run: %s", e)
                self.project_tags = False
                tags = []
            self._tags = {t["name"]: t["id"] for t in tags if t.get("name") and t.get("id")}
            self._tag_names = {v: k for k, v in self._tags.items()}
        return self._tags

    def _tag_id(self, name: str) -> str:
        """The id of the tag with this name, creating the tag if you don't have it yet."""
        tags = self._load_tags()
        if name not in tags:
            log.info("Habitica: creating tag %s", repr(name) if self.log_names else "for a project")
            tag = self.client.create_tag(name)
            tags[name] = tag["id"]
            self._tag_names[tag["id"]] = name
        return tags[name]

    def _tag_change(self, task: dict, wp: WorkPackage) -> dict | None:
        """Which managed tags to add and remove so the To-Do carries only its project's tag."""
        if not self.project_tags:
            return None
        wanted = self.tag_name(wp)
        tags = self._load_tags()
        if not self.project_tags:  # loading failed
            return None
        current = [tid for tid in task.get("tags") or [] if self._is_managed(self._tag_names.get(tid, ""))]
        wanted_id = tags.get(wanted) if wanted else None
        remove = [tid for tid in current if tid != wanted_id]
        add = wanted if wanted and (wanted_id is None or wanted_id not in current) else None
        if not (add or remove):
            return None
        return {"add": add, "remove": remove}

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

    def fields(self, wp: WorkPackage) -> dict:
        f = task_fields(wp)
        return {
            "text": f.title,
            "notes": f.notes,
            "date": f.due,
            "priority": self.priority_map.get((f.priority or "").lower(), 1),
        }

    def create(self, wp):
        fields = {**self.fields(wp), "alias": self.alias_for(wp.id)}
        if not fields["date"]:
            del fields["date"]
        name = self.tag_name(wp)
        if name:
            try:
                tag_id = self._tag_id(name)
                if self.project_tags:
                    fields["tags"] = [tag_id]  # set in the create request: no extra call
            except SignInError:
                raise
            except ApiError as e:
                log.warning("Habitica: could not create the project tag (added next run): %s", e)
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
                current, value = (current or "")[:10] or None, (value or "")[:10] or None
            elif key == "priority":
                current = float(current) if current is not None else None
                value = float(value)
            else:
                current, value = (current or "").strip(), (value or "").strip()
            if current != value:
                changes[key] = wanted[key]
        tags = self._tag_change(task, wp)
        if tags:
            changes["tags"] = tags
        return changes

    def update(self, task, changes):
        changes = dict(changes)
        tags = changes.pop("tags", None)
        if changes:
            self.client.update_task(task["id"], **changes)
        if tags:
            if tags["add"]:
                self.client.add_tag(task["id"], self._tag_id(tags["add"]))
            for tag_id in tags["remove"]:
                self.client.remove_tag(task["id"], tag_id)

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


# ------------------------------------------------------------ Google Tasks
DONE_MARKER = "[done] "
_LINK_RE = re.compile(r"^OpenProject #(\d+)(?=\s|·|$)")


class GoogleTasksTarget(Target):
    name = "Google Tasks"

    def __init__(self, client: GoogleTasksClient, list_title: str = "OpenProject"):
        self.client = client
        self.list_title = list_title
        self._list_id: str | None = None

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
            wp_id = self.linked_id(task)
            if wp_id is None:
                continue
            if task.get("status") == "completed":
                completed.setdefault(wp_id, task)
            else:
                active[wp_id] = task
        return active, {k: v for k, v in completed.items() if k not in active}

    def fields(self, wp: WorkPackage) -> dict:
        f = task_fields(wp)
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
        self.client.insert_task(self.list_id(), **fields)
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
