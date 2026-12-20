"""Two-way link between OpenProject work packages and Habitica To-Dos.

How the link works (no database needed):
  Every Habitica To-Do created by this tool gets the alias ``<prefix>-<work package id>``
  (e.g. ``op-123``). Each run rebuilds the mapping from those aliases.

Rules applied on each run:
  * Open work package with no linked To-Do      -> create a Habitica To-Do
  * Open work package with an active To-Do      -> update title/notes/due date/difficulty
  * Open work package whose To-Do was checked off in Habitica
                                                -> set the work package to the "done" status
  * Linked To-Do whose work package was closed in OpenProject
                                                -> check off the To-Do (you get the reward)
  * Linked To-Do whose work package was deleted, or no longer matches the
    filter (e.g. reassigned to someone else)   -> delete the To-Do

When a pair is finished, the To-Do's alias is renamed to ``<prefix>-<id>-done-<timestamp>``
so a reopened work package gets a fresh To-Do instead of being closed again.
"""

from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass, field

from .config import Config
from .habitica import HabiticaClient
from .http import ApiError
from .openproject import OpenProjectClient, WorkPackage

log = logging.getLogger(__name__)

MAX_NOTES_DESCRIPTION = 1500


@dataclass
class SyncResult:
    created: list[int] = field(default_factory=list)
    updated: list[int] = field(default_factory=list)
    closed_in_openproject: list[int] = field(default_factory=list)
    completed_in_habitica: list[int] = field(default_factory=list)
    removed_from_habitica: list[int] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    def summary(self) -> str:
        parts = [
            f"created {len(self.created)}",
            f"updated {len(self.updated)}",
            f"closed in OpenProject {len(self.closed_in_openproject)}",
            f"completed in Habitica {len(self.completed_in_habitica)}",
            f"removed from Habitica {len(self.removed_from_habitica)}",
        ]
        if self.errors:
            parts.append(f"errors {len(self.errors)}")
        return ", ".join(parts)


class Syncer:
    def __init__(
        self,
        config: Config,
        openproject: OpenProjectClient,
        habitica: HabiticaClient,
        dry_run: bool = False,
    ):
        self.cfg = config
        self.op = openproject
        self.hab = habitica
        self.dry_run = dry_run
        self._alias_re = re.compile(rf"^{re.escape(config.alias_prefix)}-(\d+)$")

    # -- alias helpers -------------------------------------------------
    def alias_for(self, wp_id: int) -> str:
        return f"{self.cfg.alias_prefix}-{wp_id}"

    def linked_id(self, task: dict) -> int | None:
        m = self._alias_re.match(task.get("alias") or "")
        return int(m.group(1)) if m else None

    # -- mapping work package -> To-Do fields -------------------------
    def todo_fields(self, wp: WorkPackage) -> dict:
        header = f"OpenProject #{wp.id}"
        if wp.project:
            header += f" · {wp.project}"
        notes = f"{header}\n{wp.url}"
        description = wp.description.strip()
        if description:
            if len(description) > MAX_NOTES_DESCRIPTION:
                description = description[:MAX_NOTES_DESCRIPTION].rstrip() + "…"
            notes += f"\n\n{description}"
        priority = self.cfg.priority_map.get((wp.priority or "").lower(), 1)
        return {
            "text": wp.subject,
            "notes": notes,
            "date": wp.due_date,
            "priority": priority,
        }

    @staticmethod
    def _changed_fields(task: dict, wanted: dict) -> dict:
        changes = {}
        for key, value in wanted.items():
            current = task.get(key)
            if key == "date":
                current = current[:10] if current else None
                value = value[:10] if value else None
            elif key == "priority":
                current = float(current) if current is not None else None
                value = float(value)
            elif key in ("text", "notes"):
                current = (current or "").strip()
                value = (value or "").strip()
            if current != value:
                changes[key] = wanted[key]
        return changes

    # -- main loop -----------------------------------------------------
    def run(self) -> SyncResult:
        result = SyncResult()

        open_wps = self.op.list_work_packages(
            filters=self.cfg.openproject_filters, project=self.cfg.openproject_project
        )
        open_by_id = {wp.id: wp for wp in open_wps}

        active: dict[int, dict] = {}
        for task in self.hab.todos():
            wp_id = self.linked_id(task)
            if wp_id is not None:
                active[wp_id] = task
        completed: dict[int, dict] = {}
        for task in self.hab.completed_todos():
            wp_id = self.linked_id(task)
            if wp_id is not None and wp_id not in active:
                completed[wp_id] = task

        log.info(
            "OpenProject: %d open work packages; Habitica: %d linked active, %d linked completed",
            len(open_by_id), len(active), len(completed),
        )

        for wp in open_wps:
            try:
                if wp.id in active:
                    self._update(wp, active[wp.id], result)
                elif wp.id in completed:
                    self._close_in_openproject(wp, completed[wp.id], result)
                else:
                    self._create(wp, result)
            except ApiError as e:
                self._error(result, f"work package #{wp.id}: {e}")

        for wp_id, task in active.items():
            if wp_id in open_by_id:
                continue
            try:
                self._handle_no_longer_open(wp_id, task, result)
            except ApiError as e:
                self._error(result, f"work package #{wp_id}: {e}")

        return result

    # -- actions -------------------------------------------------------
    def _create(self, wp: WorkPackage, result: SyncResult) -> None:
        fields = {**self.todo_fields(wp), "alias": self.alias_for(wp.id)}
        if not fields["date"]:
            del fields["date"]
        if self.cfg.log_task_titles:
            log.info("Create To-Do for #%d %r", wp.id, wp.subject)
        else:
            log.info("Create To-Do for #%d", wp.id)
        if not self.dry_run:
            try:
                self.hab.create_todo(**fields)
            except ApiError as e:
                # The alias may still belong to an older To-Do that is not in the
                # "recently completed" list Habitica returns. Look it up directly.
                existing = self.hab.get_task(fields["alias"]) if e.status == 400 else None
                if existing is None:
                    raise
                if existing.get("completed"):
                    self._close_in_openproject(wp, existing, result)
                else:
                    self._update(wp, existing, result)
                return
        result.created.append(wp.id)

    def _update(self, wp: WorkPackage, task: dict, result: SyncResult) -> None:
        changes = self._changed_fields(task, self.todo_fields(wp))
        if not changes:
            return
        log.info("Update To-Do for #%d (%s)", wp.id, ", ".join(sorted(changes)))
        if not self.dry_run:
            self.hab.update_task(task["id"], **changes)
        result.updated.append(wp.id)

    def _close_in_openproject(self, wp: WorkPackage, task: dict, result: SyncResult) -> None:
        status = self.op.status_by_name(self.cfg.openproject_done_status)
        if status is None:
            raise ApiError(
                "OpenProject", 0,
                f"status {self.cfg.openproject_done_status!r} not found; set OPENPROJECT_DONE_STATUS",
            )
        log.info("To-Do checked off in Habitica -> set #%d to %r", wp.id, status["name"])
        if not self.dry_run:
            self.op.set_status(wp, status["_links"]["self"]["href"])
            if self.cfg.comment_on_close:
                try:
                    self.op.add_comment(wp.id, "Completed in Habitica (synced by task-connect).")
                except ApiError as e:
                    log.warning("Could not comment on #%d: %s", wp.id, e)
            self._archive(task)
        result.closed_in_openproject.append(wp.id)

    def _handle_no_longer_open(self, wp_id: int, task: dict, result: SyncResult) -> None:
        wp = self.op.get_work_package(wp_id)
        if wp is not None and self.op.is_closed(wp):
            if self.cfg.score_on_openproject_close:
                log.info("#%d closed in OpenProject -> check off To-Do", wp_id)
                if not self.dry_run:
                    self.hab.score_up(task["id"])
                    self._archive(task)
                result.completed_in_habitica.append(wp_id)
            else:
                log.info("#%d closed in OpenProject -> delete To-Do", wp_id)
                if not self.dry_run:
                    self.hab.delete_task(task["id"])
                result.removed_from_habitica.append(wp_id)
            return

        reason = "deleted" if wp is None else "no longer matches the filter"
        log.info("#%d %s -> delete To-Do", wp_id, reason)
        if not self.dry_run:
            self.hab.delete_task(task["id"])
        result.removed_from_habitica.append(wp_id)

    def _archive(self, task: dict) -> None:
        """Free the alias so a reopened work package gets a new To-Do."""
        alias = f"{task['alias']}-done-{int(time.time())}"
        try:
            self.hab.update_task(task["id"], alias=alias)
        except ApiError as e:
            log.warning("Could not rename alias of To-Do %s: %s", task["id"], e)

    def _error(self, result: SyncResult, message: str) -> None:
        log.error(message)
        result.errors.append(message)
