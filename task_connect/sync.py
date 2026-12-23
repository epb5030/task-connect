"""Two-way link between OpenProject work packages and one or more task apps.

Rules applied on each run, for every enabled target (Habitica, Google Tasks):

  * Open work package with no linked task     -> create a task
  * Open work package with a linked open task -> update title/notes/due date (and
                                                 Habitica difficulty)
  * Open work package whose task was completed in ANY target
                                              -> set the work package to the "done"
                                                 status, and complete its task in the
                                                 other targets
  * Linked open task whose work package was closed in OpenProject
                                              -> complete the task
  * Linked open task whose work package was deleted, or no longer matches the
    filter (e.g. reassigned to someone else) -> delete the task

With ``OPENPROJECT_IN_PROGRESS_STATUS``, a work package still in its initial status
moves to that status once you start its task (see ``_mark_started``).

With ``TWO_WAY_DUE_DATES``, a due date moved in a task app is first copied to the
work package, and from there to the other apps (see ``_pull_due_date``).

With ``SYNC_CHILDREN``, the children of a synced work package are steps of its task
(Habitica checklist items, Google subtasks) instead of tasks of their own; ticking a
step closes the child, and closing the child ticks the step (see ``_sync_steps``).

With ``SYNC_COMMENTS`` (latest or count), other people's comments on the work package
are summed up in the last part of the task notes (see ``_load_comments``).

How each target stores the link is described in ``targets.py``.

Safety brake: before anything is written, the run works out which tasks it would
remove. If that is more than ``MAX_REMOVALS`` work packages, or more than
``MAX_REMOVAL_PERCENT`` of the linked ones, or OpenProject returned no open work
packages at all while tasks would be removed, the run stops without writing
anything (raises ``SafetyBrakeError``). That protects against a mistyped filter or
project, which would otherwise make every linked task look "no longer matching".
``allow_mass_removal`` lets one run through on purpose.
"""

from __future__ import annotations

import logging
from collections import defaultdict
from dataclasses import dataclass, field

from .config import Config
from .http import ApiError, SignInError
from .openproject import OpenProjectClient, WorkPackage
from .targets import NO_MARKER, Target, comments_section, render_comments

log = logging.getLogger(__name__)

# The percentage limit only applies from this many removals on, so removing
# 1 of 2 linked tasks is not treated as a mass removal.
PERCENT_RULE_MIN_REMOVALS = 3

# Start of the comment left when a work package is moved to in progress; also how a
# later run knows it was already done.
STARTED_COMMENT = "Started in "
SYNC_SIGNATURE = "(synced by task-connect)."


class SafetyBrakeError(Exception):
    """The run would remove too many tasks; nothing was written."""


def _per_target() -> defaultdict:
    return defaultdict(list)


@dataclass
class SyncResult:
    # Per target name: work package ids.
    created: defaultdict = field(default_factory=_per_target)
    updated: defaultdict = field(default_factory=_per_target)
    completed: defaultdict = field(default_factory=_per_target)
    removed: defaultdict = field(default_factory=_per_target)
    closed_in_openproject: list[int] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    def summary(self) -> str:
        names = sorted(set(self.created) | set(self.updated) | set(self.completed) | set(self.removed))
        parts = [
            f"{name}: created {len(self.created[name])}, updated {len(self.updated[name])}, "
            f"completed {len(self.completed[name])}, removed {len(self.removed[name])}"
            for name in names
        ]
        parts.append(f"closed in OpenProject {len(self.closed_in_openproject)}")
        if self.errors:
            parts.append(f"errors {len(self.errors)}")
        return "; ".join(parts)


class Syncer:
    def __init__(
        self,
        config: Config,
        openproject: OpenProjectClient,
        targets: list[Target],
        dry_run: bool = False,
        allow_mass_removal: bool = False,
    ):
        self.cfg = config
        self.op = openproject
        self.targets = targets
        self.dry_run = dry_run
        self.allow_mass_removal = allow_mass_removal
        self._wp_cache: dict[int, WorkPackage | None] = {}
        self._signed_out: set[str] = set()  # targets whose sign-in failed this run
        self._in_progress: dict | None = None  # the in-progress status, when configured and found
        # SYNC_CHILDREN: child id -> parent id for children shown as steps, not tasks
        self._step_parent: dict[int, int] = {}
        self._closed_children: dict[int, list[WorkPackage]] = {}  # parent id -> closed children
        self._children_known = False  # False: leave steps alone this run
        self._me_href: str | None = None  # SYNC_COMMENTS: your OpenProject user

    def _label(self, wp: WorkPackage) -> str:
        return f"#{wp.id} {wp.subject!r}" if self.cfg.log_task_titles else f"#{wp.id}"

    # -- main loop -----------------------------------------------------
    def run(self) -> SyncResult:
        result = SyncResult()

        open_wps = self.op.list_work_packages(
            filters=self.cfg.openproject_filters, project=self.cfg.openproject_project
        )
        if self.cfg.sync_children:
            open_wps = self._load_children(open_wps, result)
        open_by_id = {wp.id: wp for wp in open_wps}
        log.info("OpenProject: %d open work packages", len(open_by_id))

        active: dict[str, dict[int, dict]] = {}
        completed: dict[str, dict[int, dict]] = {}
        usable: list[Target] = []
        for t in self.targets:
            try:
                active[t.name], completed[t.name] = t.linked_tasks()
            except SignInError as e:
                self._sign_in_failed(t, e, result)
                continue
            except ApiError as e:
                self._error(result, f"{t.name}: could not list tasks, skipping it this run: {e}")
                continue
            usable.append(t)
            log.info(
                "%s: %d linked open, %d linked completed",
                t.name, len(active[t.name]), len(completed[t.name]),
            )

        # Nothing has been written yet: check the planned removals first.
        self._check_safety_brake(open_wps, usable, active)

        if self.cfg.openproject_in_progress_status:
            self._in_progress = self.op.status_by_name(self.cfg.openproject_in_progress_status)
            if self._in_progress is None:
                self._error(
                    result,
                    f"status {self.cfg.openproject_in_progress_status!r} not found; "
                    "check OPENPROJECT_IN_PROGRESS_STATUS",
                )

        comments_on = self.cfg.sync_comments != "off"
        if comments_on:
            try:
                self._me_href = ((self.op.me().get("_links") or {}).get("self") or {}).get("href")
            except ApiError as e:
                self._error(result, f"OpenProject: could not read your user, comments not synced: {e}")
                comments_on = False

        for wp in open_wps:
            done_in = {t.name: completed[t.name][wp.id] for t in usable if wp.id in completed[t.name]}
            wp.comments_section = None
            if comments_on and not done_in:
                self._load_comments(wp, usable, active)
            if not done_in and self._in_progress is not None:
                self._mark_started(wp, usable, active, result)
            if not done_in and self.cfg.two_way_due_dates:
                self._pull_due_date(wp, usable, active, result)
            if not done_in:
                for t in usable:
                    if t.name in self._signed_out:
                        continue
                    try:
                        found = self._sync_open(t, wp, active[t.name].get(wp.id), result)
                    except ApiError as e:
                        self._item_error(t, wp.id, e, result)
                        continue
                    if found is not None:
                        done_in[t.name] = found
            if not done_in and self._children_known:
                self._sync_steps(wp, usable, active, result)
            if done_in:
                self._finish_from_target(wp, done_in, usable, active, result)

        for t in usable:
            for wp_id, task in active[t.name].items():
                if wp_id in open_by_id or t.name in self._signed_out:
                    continue
                try:
                    self._handle_no_longer_open(t, wp_id, task, result)
                except ApiError as e:
                    self._item_error(t, wp_id, e, result)

        return result

    # -- comments in the notes -----------------------------------------
    def _load_comments(self, wp: WorkPackage, usable: list[Target], active) -> None:
        """Set wp.comments_section, reading the comments only if the work package changed.

        The section records the work package's updatedAt from when it was written. If a
        linked task holds a section with the current updatedAt, it is reused as it is.
        Comment text is never logged.
        """
        current = None
        for t in usable:
            task = active[t.name].get(wp.id)
            if task is None or t.name in self._signed_out:
                continue
            section, checked = comments_section(t.task_notes(task))
            if section and wp.updated_at and checked == wp.updated_at:
                wp.comments_section = section  # unchanged since: no request
                return
            current = current or section
        try:
            comments = self.op.list_comment_activities(wp.id)
        except ApiError as e:
            log.warning("Could not read the comments of #%d, keeping the notes as they are: %s", wp.id, e)
            wp.comments_section = current
            return
        others = [c for c in comments
                  if c.user_href != self._me_href and not c.text.rstrip().endswith(SYNC_SIGNATURE)]
        since_reply = False
        if self.cfg.sync_comments == "count":
            mine = [i for i, c in enumerate(comments) if c.user_href == self._me_href]
            if mine:
                since_reply = True
                last = comments[mine[-1]]
                others = [c for c in others if c.created_at > last.created_at]
        wp.comments_section = render_comments(
            self.cfg.sync_comments, wp.updated_at or "?", others, since_reply)
        log.info("#%d: %d comment(s) from others", wp.id, len(others))

    # -- children as steps ---------------------------------------------
    def _load_children(self, open_wps: list[WorkPackage], result: SyncResult) -> list[WorkPackage]:
        """Attach each work package's children; return the work packages that get a task.

        A child that is in the list itself (assigned to you, matching the filter) is shown
        only as a step of its parent. Only one level: a step's own children are ignored,
        unless they are in the list, where they get a task of their own.
        """
        open_ids = {w.id for w in open_wps}
        by_id = {w.id: w for w in open_wps}

        def is_step(w: WorkPackage, seen=()) -> bool:
            parent = by_id.get(w.parent_id) if w.parent_id in open_ids else None
            if parent is None or parent.id in seen:
                return False
            return not is_step(parent, (*seen, w.id))  # the child of a step is not a step

        self._step_parent = {w.id: w.parent_id for w in open_wps if is_step(w)}
        top = [w for w in open_wps if w.id not in self._step_parent]
        try:
            children = self.op.children_of([w.id for w in top])
        except ApiError as e:
            # Without the children, every step would look removed: leave steps alone.
            self._error(result, f"OpenProject: could not read child work packages, steps not synced: {e}")
            return top
        parents = {w.id: w for w in top}
        for child in sorted(children, key=lambda c: c.id):
            parent = parents.get(child.parent_id)
            if parent is None:
                continue
            if self.op.is_closed(child):
                self._closed_children.setdefault(parent.id, []).append(child)
            else:
                parent.children.append(child)
        self._children_known = True
        return top

    def _sync_steps(self, wp: WorkPackage, usable: list[Target], active, result: SyncResult) -> None:
        """Bring the steps of each app's task in line with the work package's children.

        Ticked in any app -> close the child (then every app ticks it). Closed in
        OpenProject -> tick it. A finished step is unlinked, so it is left alone after
        that and a reopened child gets a new step. New child -> add a step; renamed ->
        rename it; no longer a child -> remove the step.
        """
        tasks = [(t, active[t.name][wp.id]) for t in usable
                 if t.name not in self._signed_out and wp.id in active[t.name]]
        if not tasks:
            return
        steps = {t.name: t.steps(task) for t, task in tasks}

        for child in list(wp.children):
            ticked_in = sorted(t.name for t, _ in tasks
                               if child.id in steps[t.name] and t.step_done(steps[t.name][child.id]))
            if ticked_in:
                self._close_child(wp, child, ticked_in, result)

        children = [*wp.children, *self._closed_children.get(wp.id, [])]
        for t, task in tasks:
            linked = dict(steps[t.name])
            changed = False
            try:
                for child in children:
                    step = linked.pop(child.id, None)
                    closed = self.op.is_closed(child)
                    if step is None:
                        if not closed:
                            log.info("%s: add step #%d to the task for #%d", t.name, child.id, wp.id)
                            changed = True
                            if not self.dry_run:
                                t.add_step(task, child)
                        continue
                    done = t.step_done(step)
                    if closed:
                        log.info("%s: step #%d of #%d is done -> %s", t.name, child.id, wp.id,
                                 "unlink it" if done else "tick it")
                        changed = True
                        if not self.dry_run:
                            (t.unlink_step if done else t.tick_step)(task, step)
                    elif done:
                        pass  # closing the child failed above; the next run tries again
                    elif t.step_renamed(step, child):
                        log.info("%s: rename step #%d of #%d", t.name, child.id, wp.id)
                        changed = True
                        if not self.dry_run:
                            t.rename_step(task, step, child)
                for child_id, step in linked.items():
                    log.info("%s: #%d is no longer a child of #%d -> remove its step", t.name, child_id, wp.id)
                    changed = True
                    if not self.dry_run:
                        t.remove_step(task, step)
            except ApiError as e:
                self._item_error(t, wp.id, e, result)
            if changed and wp.id not in result.updated[t.name]:
                result.updated[t.name].append(wp.id)

    def _close_child(self, wp: WorkPackage, child: WorkPackage, names: list[str], result: SyncResult) -> None:
        status = self.op.status_by_name(self.cfg.openproject_done_status)
        if status is None:
            self._error(result, f"work package #{child.id}: status {self.cfg.openproject_done_status!r} "
                                "not found; set OPENPROJECT_DONE_STATUS")
            return
        shown = ", ".join(names)
        log.info("Step ticked in %s -> set #%d (child of #%d) to %r", shown, child.id, wp.id, status["name"])
        if self.dry_run:
            result.closed_in_openproject.append(child.id)
            return
        try:
            self.op.set_status(child, status["_links"]["self"]["href"])
        except ApiError as e:
            self._error(result, f"work package #{child.id}: {e}")  # stays ticked: tried again next run
            return
        if self.cfg.comment_on_close:
            try:
                self.op.add_comment(child.id, f"Completed in {shown} {SYNC_SIGNATURE}")
            except ApiError as e:
                log.warning("Could not comment on #%d: %s", child.id, e)
        result.closed_in_openproject.append(child.id)

    # -- safety brake --------------------------------------------------
    def _lookup(self, wp_id: int) -> WorkPackage | None:
        if wp_id not in self._wp_cache:
            self._wp_cache[wp_id] = self.op.get_work_package(wp_id)
        return self._wp_cache[wp_id]

    def _planned_removals(self, open_ids: set[int], usable: list[Target], active) -> set[int]:
        """Work package ids whose tasks this run would delete (closed ones are completions)."""
        removals: set[int] = set()
        for t in usable:
            for wp_id in active[t.name]:
                if wp_id in open_ids or wp_id in removals or wp_id in self._step_parent:
                    continue  # a child now shown as a step is expected to lose its task
                try:
                    wp = self._lookup(wp_id)
                except ApiError:
                    continue  # unknown for now; the item is reported as an error later
                if wp is None or not self.op.is_closed(wp):
                    removals.add(wp_id)
        return removals

    def _check_safety_brake(self, open_wps: list[WorkPackage], usable: list[Target], active) -> None:
        open_ids = {wp.id for wp in open_wps}
        linked = set().union(*(active[t.name].keys() for t in usable)) if usable else set()
        removals = self._planned_removals(open_ids, usable, active)
        if not removals:
            return
        share = 100 * len(removals) / len(linked)
        reasons = []
        if not open_wps:
            reasons.append("OpenProject returned no open work packages")
        if len(removals) > self.cfg.max_removals:
            reasons.append(f"more than MAX_REMOVALS={self.cfg.max_removals}")
        if len(removals) >= PERCENT_RULE_MIN_REMOVALS and share > self.cfg.max_removal_percent:
            reasons.append(f"more than MAX_REMOVAL_PERCENT={self.cfg.max_removal_percent:g}%")
        if not reasons:
            return
        summary = (
            f"this run would remove the tasks of {len(removals)} of {len(linked)} linked "
            f"work packages ({share:.0f}%): " + "; ".join(reasons)
        )
        if self.allow_mass_removal:
            log.warning("Safety brake overridden: %s", summary)
            return
        raise SafetyBrakeError(
            f"Safety brake: {summary}. Nothing was changed. This usually means "
            "OPENPROJECT_FILTERS or OPENPROJECT_PROJECT is wrong, or OpenProject access "
            "changed. If you meant it, run once with --allow-mass-removal."
        )

    # -- actions -------------------------------------------------------
    def _sync_open(self, t: Target, wp: WorkPackage, task: dict | None, result: SyncResult) -> dict | None:
        """Create or update the task. Returns a completed linked task if one turns up."""
        if task is not None:
            changes = t.changes(task, wp)
            if changes:
                log.info("%s: update task for #%d (%s)", t.name, wp.id, ", ".join(sorted(changes)))
                if not self.dry_run:
                    t.update(task, changes)
                result.updated[t.name].append(wp.id)
            return None
        log.info("%s: create task for %s", t.name, self._label(wp))
        if self.dry_run:
            result.created[t.name].append(wp.id)
            return None
        found = t.create(wp)
        if found is None:
            result.created[t.name].append(wp.id)
        return found

    def _mark_started(self, wp: WorkPackage, usable: list[Target], active, result: SyncResult) -> None:
        """Move a work package you started (a checklist item or subtask done) to in progress.

        Only from the initial status (OpenProject's default status, e.g. "New"), so a
        work package is never moved back. A comment records it; a work package that
        already has that comment is left alone, so it happens once even if someone sets
        the status back to "New" later.
        """
        status = self.op.statuses().get(wp.status_href or "") or {}
        if not status.get("isDefault"):
            return
        started_in = sorted(
            t.name for t in usable
            if t.name not in self._signed_out
            and wp.id in active[t.name]
            and t.task_started(active[t.name][wp.id])
        )
        if not started_in:
            return
        names = ", ".join(started_in)
        target = self._in_progress
        try:
            if any(c.startswith(STARTED_COMMENT) and c.rstrip().endswith(SYNC_SIGNATURE)
                   for c in self.op.list_comments(wp.id)):
                return  # done before
            log.info("Task started in %s -> set #%d to %r", names, wp.id, target["name"])
            if self.dry_run:
                return
            comment = f"{STARTED_COMMENT}{names} {SYNC_SIGNATURE}"
            try:
                self.op.set_status(wp, target["_links"]["self"]["href"])
            except ApiError as e:
                # Still leave the comment: your team sees it, and it isn't tried again.
                self._error(result, f"work package #{wp.id}: could not set status {target['name']!r}: {e}")
                comment = f"{STARTED_COMMENT}{names}; status {target['name']!r} could not be set {SYNC_SIGNATURE}"
            self.op.add_comment(wp.id, comment)
        except ApiError as e:
            self._error(result, f"work package #{wp.id}: {e}")

    def _pull_due_date(self, wp: WorkPackage, usable: list[Target], active, result: SyncResult) -> None:
        """Copy a due date moved in a task app to the work package.

        Each task's notes record the due date as of the last sync. A task whose date
        differs from that record was moved in the app; OpenProject moved it if its date
        differs. Only an app-side move is copied back: when OpenProject also moved it,
        or two apps moved it to different dates, OpenProject wins. After this, the normal
        update brings every task (and its record) in line with the work package.
        """
        op_due = (wp.due_date or "")[:10] or None
        moved: dict[str, str | None] = {}  # target name -> new date
        op_moved = False
        for t in usable:
            task = active[t.name].get(wp.id)
            if task is None or t.name in self._signed_out:
                continue
            synced = t.task_synced_due(task)
            if synced is NO_MARKER:
                continue  # first run with the option on, or notes edited: OpenProject wins
            if op_due != synced:
                op_moved = True
            app_due = t.task_due(task)
            if app_due != synced:
                moved[t.name] = app_due
        if not moved:
            return
        names = ", ".join(sorted(moved))
        if op_moved:
            log.warning("#%d: due date moved in OpenProject and in %s; keeping OpenProject's", wp.id, names)
            return
        if len(set(moved.values())) > 1:
            log.warning("#%d: due date moved to different dates in %s; keeping OpenProject's", wp.id, names)
            return
        new_due = next(iter(moved.values()))
        shown = new_due or "no due date"
        log.info("Due date moved in %s -> set #%d to %s", names, wp.id, shown)
        if self.dry_run:
            wp.due_date = new_due
            return
        try:
            self.op.set_due_date(wp, new_due)
        except ApiError as e:
            # The tasks get OpenProject's date back below, so this isn't retried.
            self._error(result, f"work package #{wp.id}: could not set the due date from {names}, "
                                f"keeping OpenProject's: {e}")
            return
        if self.cfg.comment_on_close:
            try:
                self.op.add_comment(wp.id, f"Due date moved to {shown} in {names} {SYNC_SIGNATURE}")
            except ApiError as e:
                log.warning("Could not comment on #%d: %s", wp.id, e)

    def _finish_from_target(self, wp, done_in, usable, active, result) -> None:
        """A task was completed in a target: close the work package, then finish the others."""
        status = self.op.status_by_name(self.cfg.openproject_done_status)
        if status is None:
            self._error(
                result,
                f"work package #{wp.id}: status {self.cfg.openproject_done_status!r} not found; "
                "set OPENPROJECT_DONE_STATUS",
            )
            return
        names = ", ".join(sorted(done_in))
        log.info("Task completed in %s -> set #%d to %r", names, wp.id, status["name"])
        if not self.dry_run:
            try:
                self.op.set_status(wp, status["_links"]["self"]["href"])
            except ApiError as e:
                # Leave the tasks linked so the next run tries again.
                self._error(result, f"work package #{wp.id}: {e}")
                return
            if self.cfg.comment_on_close:
                try:
                    self.op.add_comment(wp.id, f"Completed in {names} {SYNC_SIGNATURE}")
                except ApiError as e:
                    log.warning("Could not comment on #%d: %s", wp.id, e)
        result.closed_in_openproject.append(wp.id)

        for t in usable:
            if t.name in self._signed_out:
                continue
            try:
                if t.name in done_in:
                    if not self.dry_run:
                        t.archive(done_in[t.name])
                elif wp.id in active[t.name]:
                    self._complete(t, wp.id, active[t.name].pop(wp.id), result)
            except ApiError as e:
                self._item_error(t, wp.id, e, result)

    def _handle_no_longer_open(self, t: Target, wp_id: int, task: dict, result: SyncResult) -> None:
        if wp_id in self._step_parent:
            log.info("#%d is now a step of #%d -> delete its own %s task", wp_id, self._step_parent[wp_id], t.name)
            if not self.dry_run:
                t.delete(task)
            result.removed[t.name].append(wp_id)
            return
        wp = self._lookup(wp_id)
        if wp is not None and self.op.is_closed(wp):
            log.info("#%d closed in OpenProject -> complete %s task", wp_id, t.name)
            self._complete(t, wp_id, task, result)
            return
        reason = "deleted" if wp is None else "no longer matches the filter"
        log.info("#%d %s -> delete %s task", wp_id, reason, t.name)
        if not self.dry_run:
            t.delete(task)
        result.removed[t.name].append(wp_id)

    def _complete(self, t: Target, wp_id: int, task: dict, result: SyncResult) -> None:
        if self.dry_run:
            result.completed[t.name].append(wp_id)
            return
        outcome = t.complete(task)
        (result.removed if outcome == "removed" else result.completed)[t.name].append(wp_id)

    def _item_error(self, t: Target, wp_id: int, e: ApiError, result: SyncResult) -> None:
        if isinstance(e, SignInError):
            self._sign_in_failed(t, e, result)
        else:
            self._error(result, f"{t.name}, work package #{wp_id}: {e}")

    def _sign_in_failed(self, t: Target, e: SignInError, result: SyncResult) -> None:
        """Report a rejected sign-in once and leave that app alone for the rest of the run."""
        if t.name not in self._signed_out:
            self._signed_out.add(t.name)
            self._error(result, f"{t.name} was skipped this run. {e}")

    def _error(self, result: SyncResult, message: str) -> None:
        log.error(message)
        result.errors.append(message)
