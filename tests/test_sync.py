from __future__ import annotations

from dataclasses import replace

import pytest

from task_connect.config import Config
from task_connect.http import ApiError, SignInError
from task_connect.openproject import WorkPackage
from task_connect.sync import SafetyBrakeError, Syncer
from task_connect.targets import GoogleTasksTarget, HabiticaTarget

OPEN = "/api/v3/statuses/1"
CLOSED = "/api/v3/statuses/12"
DOING = "/api/v3/statuses/7"
HAB = "Habitica"
GOO = "Google Tasks"


def wp(id, subject="Task", status=OPEN, **kw):
    return WorkPackage(
        id=id,
        subject=subject,
        description=kw.get("description", ""),
        due_date=kw.get("due_date"),
        priority=kw.get("priority", "Normal"),
        project=kw.get("project", "Demo"),
        status_href=status,
        status_name="New" if status == OPEN else "Closed",
        lock_version=kw.get("lock_version", 3),
        url=f"https://op.example/work_packages/{id}",
        parent_id=kw.get("parent_id"),
    )


class FakeOpenProject:
    def __init__(self, open_wps, all_wps=None, fail_status=False):
        self.open_wps = open_wps
        self.all_wps = {w.id: w for w in (all_wps or open_wps)}
        self.status_changes = []
        self.comments = []
        self.lookups = []
        self.fail_status = fail_status

    def list_work_packages(self, filters=None, project=None):
        return list(self.open_wps)

    def get_work_package(self, wp_id):
        self.lookups.append(wp_id)
        return self.all_wps.get(wp_id)

    activities: dict = {}
    activity_reads: list = []
    fail_activities = False

    def me(self):
        return {"name": "Me", "_links": {"self": {"href": "/api/v3/users/1"}}}

    def list_comment_activities(self, wp_id):
        self.activity_reads = [*self.activity_reads, wp_id]
        if self.fail_activities:
            raise ApiError("OpenProject", 500, "boom")
        return list(self.activities.get(wp_id, []))

    fail_children = False

    def children_of(self, parent_ids):
        if self.fail_children:
            raise ApiError("OpenProject", 500, "boom")
        self.children_reads = getattr(self, "children_reads", 0) + 1
        everything = {**self.all_wps, **{w.id: w for w in self.open_wps}}
        found = [w for w in everything.values() if w.parent_id in parent_ids]
        for w in everything.values():
            w.children = []  # each run reads them afresh, like the API
        return found

    def statuses(self):
        return {
            OPEN: {"name": "New", "isClosed": False, "isDefault": True, "_links": {"self": {"href": OPEN}}},
            DOING: {"name": "In progress", "isClosed": False, "_links": {"self": {"href": DOING}}},
            CLOSED: {"name": "Closed", "isClosed": True, "_links": {"self": {"href": CLOSED}}},
        }

    fail_progress = False

    def list_comments(self, wp_id):
        self.comment_reads = getattr(self, "comment_reads", 0) + 1
        return [text for i, text in self.comments if i == wp_id]

    def status_by_name(self, name):
        return next((s for s in self.statuses().values() if s["name"].lower() == name.lower()), None)

    def is_closed(self, w):
        return self.statuses()[w.status_href]["isClosed"]

    def set_status(self, w, href):
        if self.fail_status or (self.fail_progress and href == DOING):
            raise ApiError("OpenProject", 422, "Status is invalid")
        self.status_changes.append((w.id, href, w.lock_version))
        w.status_href = href
        w.lock_version += 1

    def add_comment(self, wp_id, text):
        self.comments.append((wp_id, text))

    fail_due = False
    due_changes: list = []

    def set_due_date(self, w, due):
        if self.fail_due:
            raise ApiError("OpenProject", 422, "Finish date must be after the start date")
        self.due_changes = [*self.due_changes, (w.id, due, w.lock_version)]
        w.due_date = due
        w.lock_version += 1


class FakeHabitica:
    def __init__(self, todos=(), completed=()):
        self.tasks = {t["id"]: dict(t) for t in [*todos, *completed]}
        self.created, self.updated, self.scored, self.deleted = [], [], [], []
        self._n = 0

    def todos(self):
        return [t for t in self.tasks.values() if not t.get("completed")]

    def completed_todos(self):
        return [t for t in self.tasks.values() if t.get("completed")]

    def get_task(self, key):
        return next((t for t in self.tasks.values() if key in (t["id"], t.get("alias"))), None)

    def create_todo(self, **fields):
        if any(t.get("alias") == fields.get("alias") for t in self.tasks.values()):
            raise ApiError("Habitica", 400, "alias already used")
        self._n += 1
        task = {"id": f"new-{self._n}", "completed": False, **fields}
        self.tasks[task["id"]] = task
        self.created.append(fields)
        return task

    def update_task(self, task_id, **fields):
        self.tasks[task_id].update(fields)
        self.updated.append((task_id, fields))

    def score_up(self, task_id):
        self.tasks[task_id]["completed"] = True
        self.scored.append(task_id)

    def delete_task(self, task_id):
        del self.tasks[task_id]
        self.deleted.append(task_id)

    # checklist
    def _item(self, task_id, item_id):
        return next(i for i in self.tasks[task_id]["checklist"] if i["id"] == item_id)

    def add_checklist_item(self, task_id, text):
        items = self.tasks[task_id].setdefault("checklist", [])
        items.append({"id": f"c{len(items) + 1}-{task_id}", "text": text, "completed": False})
        self.checklist_calls = [*getattr(self, "checklist_calls", []), ("add", task_id, text)]

    def update_checklist_item(self, task_id, item_id, text):
        self._item(task_id, item_id)["text"] = text
        self.checklist_calls = [*getattr(self, "checklist_calls", []), ("text", task_id, text)]

    def score_checklist_item(self, task_id, item_id):
        item = self._item(task_id, item_id)
        item["completed"] = not item["completed"]
        self.checklist_calls = [*getattr(self, "checklist_calls", []), ("score", task_id, item_id)]

    def delete_checklist_item(self, task_id, item_id):
        self.tasks[task_id]["checklist"].remove(self._item(task_id, item_id))
        self.checklist_calls = [*getattr(self, "checklist_calls", []), ("delete", task_id, item_id)]


class FakeGoogle:
    def __init__(self, tasks=(), has_list=True):
        self.lists = [{"id": "L1", "title": "OpenProject"}] if has_list else []
        self.tasks_by_id = {t["id"]: dict(t) for t in tasks}
        self.inserted, self.patched, self.deleted = [], [], []
        self._n = 0

    def find_list(self, title):
        return next((tl for tl in self.lists if tl["title"] == title), None)

    def create_list(self, title):
        tl = {"id": f"L{len(self.lists) + 1}", "title": title}
        self.lists.append(tl)
        return tl

    def tasks(self, list_id):
        return list(self.tasks_by_id.values())

    def insert_task(self, list_id, parent=None, **fields):
        self._n += 1
        task = {"id": f"g{self._n}", "status": "needsAction", **fields, **({"parent": parent} if parent else {})}
        self.tasks_by_id[task["id"]] = task
        self.inserted.append(fields)
        return task

    def patch_task(self, list_id, task_id, **fields):
        self.tasks_by_id[task_id].update(fields)
        self.patched.append((task_id, fields))

    def delete_task(self, list_id, task_id):
        del self.tasks_by_id[task_id]
        self.deleted.append(task_id)


def gtask(id, wp_id, status="needsAction", **kw):
    return {"id": id, "title": kw.get("title", "Task"), "status": status,
            "notes": kw.get("notes", f"OpenProject #{wp_id} · Demo\nhttps://op.example/work_packages/{wp_id}")}


@pytest.fixture
def cfg():
    return Config(
        openproject_url="https://op.example",
        openproject_api_key="k",
        habitica_user_id="u",
        habitica_api_token="t",
    )


def hab_target(hab, cfg):
    return HabiticaTarget(hab, cfg.alias_prefix, cfg.priority_map, cfg.score_on_openproject_close)


def run(cfg, op, hab=None, google=None, dry_run=False, allow_mass_removal=False):
    targets = []
    if hab is not None:
        targets.append(hab_target(hab, cfg))
    if google is not None:
        targets.append(GoogleTasksTarget(google))
    return Syncer(cfg, op, targets, dry_run=dry_run, allow_mass_removal=allow_mass_removal).run()


# ------------------------------------------------------------------ Habitica
def test_creates_todo_for_new_work_package(cfg):
    op = FakeOpenProject([wp(5, "Write report", due_date="2026-12-24", priority="High", description="Details")])
    hab = FakeHabitica()
    result = run(cfg, op, hab)
    assert result.created[HAB] == [5]
    created = hab.created[0]
    assert created["alias"] == "op-5"
    assert created["text"] == "Write report"
    assert created["date"] == "2026-12-24"
    assert created["priority"] == 1.5
    assert "https://op.example/work_packages/5" in created["notes"]
    assert "Details" in created["notes"]


def test_second_run_is_a_no_op(cfg):
    op = FakeOpenProject([wp(5, due_date="2026-12-24")])
    hab = FakeHabitica()
    run(cfg, op, hab)
    next(iter(hab.tasks.values()))["date"] = "2026-12-24T00:00:00.000Z"  # Habitica returns a timestamp
    result = run(cfg, op, hab)
    assert not result.created[HAB] and not result.updated[HAB]


def test_updates_changed_subject(cfg):
    hab = FakeHabitica(todos=[{"id": "a", "alias": "op-5", "text": "Old", "notes": "", "priority": 1}])
    result = run(cfg, FakeOpenProject([wp(5, "New title")]), hab)
    assert result.updated[HAB] == [5]
    assert hab.tasks["a"]["text"] == "New title"


def test_completed_in_habitica_closes_work_package(cfg):
    op = FakeOpenProject([wp(5, lock_version=7)])
    hab = FakeHabitica(completed=[{"id": "a", "alias": "op-5", "text": "Task", "completed": True}])
    result = run(cfg, op, hab)
    assert result.closed_in_openproject == [5]
    assert op.status_changes == [(5, CLOSED, 7)]
    assert op.comments and "Habitica" in op.comments[0][1]
    assert hab.tasks["a"]["alias"].startswith("op-5-done-")


def test_closed_in_openproject_checks_off_todo(cfg):
    op = FakeOpenProject([], all_wps=[wp(5, status=CLOSED)])
    hab = FakeHabitica(todos=[{"id": "a", "alias": "op-5", "text": "Task"}])
    result = run(cfg, op, hab)
    assert result.completed[HAB] == [5]
    assert hab.scored == ["a"]
    assert hab.tasks["a"]["alias"].startswith("op-5-done-")


def test_closed_in_openproject_deletes_when_scoring_disabled(cfg):
    cfg.score_on_openproject_close = False
    op = FakeOpenProject([], all_wps=[wp(5, status=CLOSED)])
    hab = FakeHabitica(todos=[{"id": "a", "alias": "op-5", "text": "Task"}])
    result = run(cfg, op, hab)
    assert result.removed[HAB] == [5]
    assert hab.deleted == ["a"]


def test_deleted_or_reassigned_work_package_removes_todo(cfg):
    # 6 is open but no longer matches the filter; 5 is gone; 9 still matches.
    op = FakeOpenProject([wp(9)], all_wps=[wp(6), wp(9)])
    hab = FakeHabitica(todos=[
        {"id": "a", "alias": "op-5", "text": "x"},
        {"id": "b", "alias": "op-6", "text": "y"},
        {"id": "c", "alias": "op-9", "text": "Task"},
    ])
    result = run(cfg, op, hab)
    assert sorted(result.removed[HAB]) == [5, 6]
    assert set(hab.tasks) == {"c"}


def test_reopened_work_package_gets_new_todo(cfg):
    op = FakeOpenProject([wp(5)])
    hab = FakeHabitica(completed=[{"id": "a", "alias": "op-5", "completed": True}])
    run(cfg, op, hab)  # closes the work package and archives the alias
    op.status_changes.clear()
    result = run(cfg, op, hab)  # work package is open again
    assert result.created[HAB] == [5]
    assert op.status_changes == []


def test_unlinked_habitica_todos_are_ignored(cfg):
    hab = FakeHabitica(todos=[
        {"id": "a", "text": "Buy milk"},
        {"id": "b", "alias": "op-5-done-123", "text": "old"},
    ])
    result = run(cfg, FakeOpenProject([]), hab)
    assert not result.removed[HAB] and hab.deleted == []


def test_alias_held_by_old_completed_todo(cfg):
    """An old completed To-Do not in Habitica's last-30 list still owns the alias."""
    op = FakeOpenProject([wp(5)])
    hab = FakeHabitica(completed=[{"id": "a", "alias": "op-5", "completed": True}])
    hab.completed_todos = lambda: []
    result = run(cfg, op, hab)
    assert result.closed_in_openproject == [5]
    assert not result.created[HAB]


def test_dry_run_changes_nothing(cfg):
    op = FakeOpenProject([wp(5), wp(6)], all_wps=[wp(5), wp(6), wp(7, status=CLOSED)])
    hab = FakeHabitica(
        todos=[{"id": "c", "alias": "op-7", "text": "x"}],
        completed=[{"id": "b", "alias": "op-6", "completed": True}],
    )
    google = FakeGoogle(has_list=False)
    result = run(cfg, op, hab, google, dry_run=True)
    assert result.created[HAB] == [5]
    assert result.created[GOO] == [5]  # 6 is already done in Habitica: closed, not created
    assert result.closed_in_openproject == [6]
    assert result.completed[HAB] == [7]
    assert hab.created == hab.updated == hab.scored == hab.deleted == []
    assert google.inserted == google.patched == [] and google.lists == []
    assert op.status_changes == [] and op.comments == []


def test_errors_on_one_item_do_not_stop_the_run(cfg):
    op = FakeOpenProject([wp(5), wp(6)])
    hab = FakeHabitica()
    original = hab.create_todo

    def flaky(**fields):
        if fields["alias"] == "op-5":
            raise ApiError("Habitica", 500, "boom")
        return original(**fields)

    hab.create_todo = flaky
    result = run(cfg, op, hab)
    assert result.created[HAB] == [6]
    assert len(result.errors) == 1


def test_failed_close_keeps_link_for_retry(cfg):
    op = FakeOpenProject([wp(5)], fail_status=True)
    hab = FakeHabitica(completed=[{"id": "a", "alias": "op-5", "completed": True}])
    result = run(cfg, op, hab)
    assert result.errors and not result.closed_in_openproject
    assert hab.tasks["a"]["alias"] == "op-5"  # not archived: tried again next run


def test_titles_hidden_from_log_when_disabled(cfg, caplog):
    cfg.log_task_titles = False
    caplog.set_level("INFO")
    run(cfg, FakeOpenProject([wp(5, "Secret merger plan")]), FakeHabitica(), FakeGoogle())
    assert "#5" in caplog.text
    assert "Secret merger plan" not in caplog.text


def test_titles_logged_by_default(cfg, caplog):
    caplog.set_level("INFO")
    run(cfg, FakeOpenProject([wp(5, "Write report")]), FakeHabitica())
    assert "Write report" in caplog.text


# -------------------------------------------------------------- Google Tasks
def test_google_creates_list_and_task(cfg):
    google = FakeGoogle(has_list=False)
    result = run(cfg, FakeOpenProject([wp(5, "Write report", due_date="2026-12-24")]), google=google)
    assert result.created[GOO] == [5]
    assert google.lists == [{"id": "L1", "title": "OpenProject"}]
    task = google.inserted[0]
    assert task["title"] == "Write report"
    assert task["due"] == "2026-12-24T00:00:00.000Z"
    assert task["notes"].startswith("OpenProject #5 · Demo\n")


def test_google_no_due_date_is_left_out(cfg):
    google = FakeGoogle()
    run(cfg, FakeOpenProject([wp(5)]), google=google)
    assert "due" not in google.inserted[0]


def test_google_second_run_is_a_no_op(cfg):
    op = FakeOpenProject([wp(5, due_date="2026-12-24")])
    google = FakeGoogle()
    run(cfg, op, google=google)
    result = run(cfg, op, google=google)
    assert not result.created[GOO] and not result.updated[GOO]


def test_google_updates_changed_due_date(cfg):
    google = FakeGoogle([{**gtask("g1", 5), "due": "2026-12-24T00:00:00.000Z"}])
    result = run(cfg, FakeOpenProject([wp(5, due_date="2026-12-31")]), google=google)
    assert result.updated[GOO] == [5]
    assert google.patched == [("g1", {"due": "2026-12-31T00:00:00.000Z"})]


def test_google_completed_closes_work_package(cfg):
    op = FakeOpenProject([wp(5)])
    google = FakeGoogle([gtask("g1", 5, status="completed")])
    result = run(cfg, op, google=google)
    assert result.closed_in_openproject == [5]
    assert "Google Tasks" in op.comments[0][1]
    assert google.tasks_by_id["g1"]["notes"].startswith("[done] OpenProject #5")


def test_google_closed_in_openproject_completes_task(cfg):
    op = FakeOpenProject([], all_wps=[wp(5, status=CLOSED)])
    google = FakeGoogle([gtask("g1", 5)])
    result = run(cfg, op, google=google)
    assert result.completed[GOO] == [5]
    patched = google.tasks_by_id["g1"]
    assert patched["status"] == "completed"
    assert patched["notes"].startswith("[done] ")


def test_google_ignores_unlinked_and_deleted_tasks(cfg):
    google = FakeGoogle([
        {"id": "x", "title": "Groceries", "status": "needsAction", "notes": "milk"},
        {**gtask("y", 5), "deleted": True},
        gtask("z", 6, notes="[done] OpenProject #6 · Demo"),
    ])
    result = run(cfg, FakeOpenProject([]), google=google)
    assert not result.removed[GOO] and google.deleted == []


def test_google_reopened_work_package_gets_new_task(cfg):
    op = FakeOpenProject([wp(5)])
    google = FakeGoogle([gtask("g1", 5, status="completed")])
    run(cfg, op, google=google)
    op.status_changes.clear()
    result = run(cfg, op, google=google)
    assert result.created[GOO] == [5]
    assert op.status_changes == []


# ------------------------------------------------------------- both targets
def test_both_targets_get_new_task(cfg):
    hab, google = FakeHabitica(), FakeGoogle()
    result = run(cfg, FakeOpenProject([wp(5)]), hab, google)
    assert result.created[HAB] == [5] and result.created[GOO] == [5]


def test_done_in_google_closes_and_checks_off_habitica(cfg):
    op = FakeOpenProject([wp(5)])
    hab = FakeHabitica(todos=[{"id": "a", "alias": "op-5", "text": "Task"}])
    google = FakeGoogle([gtask("g1", 5, status="completed")])
    result = run(cfg, op, hab, google)
    assert result.closed_in_openproject == [5]
    assert len(op.status_changes) == 1
    assert hab.scored == ["a"] and result.completed[HAB] == [5]
    assert not result.created[HAB] and not result.updated[HAB]
    # Next run: nothing is open, nothing is linked any more.
    op.open_wps = []
    op.all_wps[5] = wp(5, status=CLOSED)
    result = run(cfg, op, hab, google)
    assert not result.completed[HAB] and not result.removed[GOO] and not result.closed_in_openproject


def test_closed_in_openproject_completes_both_and_looks_up_once(cfg):
    op = FakeOpenProject([], all_wps=[wp(5, status=CLOSED)])
    hab = FakeHabitica(todos=[{"id": "a", "alias": "op-5", "text": "Task"}])
    google = FakeGoogle([gtask("g1", 5)])
    result = run(cfg, op, hab, google)
    assert result.completed[HAB] == [5] and result.completed[GOO] == [5]
    assert op.lookups == [5]


def test_one_target_down_does_not_stop_the_other(cfg):
    google = FakeGoogle()
    google.tasks = lambda list_id: (_ for _ in ()).throw(ApiError("Google", 503, "down"))
    hab = FakeHabitica()
    result = run(cfg, FakeOpenProject([wp(5)]), hab, google)
    assert result.created[HAB] == [5]
    assert not result.created[GOO]
    assert any("Google Tasks" in e for e in result.errors)


# ------------------------------------------------------------- safety brake
def linked_todos(ids):
    return [{"id": f"t{i}", "alias": f"op-{i}", "text": "Task"} for i in ids]


def assert_nothing_written(op, hab, google=None):
    assert hab.created == hab.updated == hab.scored == hab.deleted == []
    assert op.status_changes == [] and op.comments == []
    if google is not None:
        assert google.inserted == google.patched == google.deleted == []


def test_brake_empty_filter_result_stops_before_any_write(cfg):
    """A mistyped filter: OpenProject returns nothing, every linked task looks unmatched."""
    op = FakeOpenProject([], all_wps=[wp(i) for i in (1, 2)])
    hab = FakeHabitica(todos=linked_todos([1, 2]))
    google = FakeGoogle([gtask("g1", 1), gtask("g2", 2)])
    with pytest.raises(SafetyBrakeError, match="no open work packages") as e:
        run(cfg, op, hab, google)
    assert "Nothing was changed" in str(e.value)
    assert_nothing_written(op, hab, google)


def test_brake_absolute_limit(cfg):
    # 11 of 100 linked work packages would be removed: 11%, but more than MAX_REMOVALS=10.
    keep = [wp(i) for i in range(1, 90)]
    op = FakeOpenProject(keep, all_wps=keep + [wp(i) for i in range(90, 101)])
    hab = FakeHabitica(todos=linked_todos(range(1, 101)))
    with pytest.raises(SafetyBrakeError, match="MAX_REMOVALS=10"):
        run(cfg, op, hab)
    assert_nothing_written(op, hab)


def test_brake_percent_limit(cfg):
    # 3 of 5 (60%) would be removed.
    op = FakeOpenProject([wp(1), wp(2)], all_wps=[wp(i) for i in range(1, 6)])
    hab = FakeHabitica(todos=linked_todos(range(1, 6)))
    with pytest.raises(SafetyBrakeError, match="MAX_REMOVAL_PERCENT=30%"):
        run(cfg, op, hab)


def test_brake_ignores_small_removals(cfg):
    # 2 of 3 removed (67%) is below the 3-removal minimum for the percent rule.
    op = FakeOpenProject([wp(1)], all_wps=[wp(i) for i in (1, 2, 3)])
    hab = FakeHabitica(todos=linked_todos([1, 2, 3]))
    result = run(cfg, op, hab)
    assert sorted(result.removed[HAB]) == [2, 3]


def test_brake_counts_each_work_package_once_across_apps(cfg):
    # 2 work packages removed in both apps = 2 removals, not 4.
    op = FakeOpenProject([wp(1)], all_wps=[wp(i) for i in (1, 2, 3)])
    hab = FakeHabitica(todos=linked_todos([1, 2, 3]))
    google = FakeGoogle([gtask(f"g{i}", i) for i in (1, 2, 3)])
    result = run(cfg, op, hab, google)
    assert sorted(result.removed[HAB]) == sorted(result.removed[GOO]) == [2, 3]


def test_closing_everything_is_not_a_mass_removal(cfg):
    # All work packages closed in OpenProject: completions, not removals.
    op = FakeOpenProject([], all_wps=[wp(i, status=CLOSED) for i in range(1, 21)])
    hab = FakeHabitica(todos=linked_todos(range(1, 21)))
    result = run(cfg, op, hab)
    assert len(result.completed[HAB]) == 20 and not result.removed[HAB]


def test_brake_override_lets_the_run_through(cfg, caplog):
    op = FakeOpenProject([], all_wps=[wp(1), wp(2)])
    hab = FakeHabitica(todos=linked_todos([1, 2]))
    result = run(cfg, op, hab, allow_mass_removal=True)
    assert sorted(result.removed[HAB]) == [1, 2]
    assert "Safety brake overridden" in caplog.text


def test_brake_also_applies_to_dry_run(cfg):
    op = FakeOpenProject([], all_wps=[wp(1)])
    hab = FakeHabitica(todos=linked_todos([1]))
    with pytest.raises(SafetyBrakeError):
        run(cfg, op, hab, dry_run=True)


def test_brake_limits_are_configurable(cfg):
    cfg.max_removals, cfg.max_removal_percent = 100, 100
    op = FakeOpenProject([wp(1)], all_wps=[wp(i) for i in range(1, 6)])
    hab = FakeHabitica(todos=linked_todos(range(1, 6)))
    assert len(run(cfg, op, hab).removed[HAB]) == 4


# ------------------------------------------------------- sign-in failures
def test_expired_google_sign_in_is_one_error_and_habitica_still_syncs(cfg):
    google = FakeGoogle()

    def signed_out(list_id):
        raise SignInError("Google", 400, "the Google sign-in has expired")

    google.tasks = signed_out
    hab = FakeHabitica()
    result = run(cfg, FakeOpenProject([wp(5), wp(6)]), hab, google)
    assert result.created[HAB] == [5, 6]
    assert result.errors == ["Google Tasks was skipped this run. Google sign-in failed: the Google sign-in has expired"]


def test_sign_in_failing_mid_run_is_reported_once_and_skips_the_rest(cfg):
    google = FakeGoogle()
    calls = []

    def insert(list_id, **fields):
        calls.append(fields)
        raise SignInError("Google", 401, "rejected")

    google.insert_task = insert
    hab = FakeHabitica()
    result = run(cfg, FakeOpenProject([wp(5), wp(6), wp(7)]), hab, google)
    assert len(calls) == 1  # no further Google calls after the first rejection
    assert len(result.errors) == 1 and "Google Tasks was skipped" in result.errors[0]
    assert result.created[HAB] == [5, 6, 7]


# ------------------------------------------------------- in-progress status
def progress(cfg):
    return replace(cfg, openproject_in_progress_status="In progress")


def hab_todo(checklist=(), **kw):
    return {"id": "a", "alias": "op-5", "text": "Task", "notes": "", "priority": 1,
            "checklist": [{"id": f"c{i}", "text": f"step {i}", "completed": done}
                          for i, done in enumerate(checklist)], **kw}


def test_in_progress_is_off_unless_configured(cfg):
    op = FakeOpenProject([wp(5)])
    run(cfg, op, FakeHabitica(todos=[hab_todo([True])]))
    assert op.status_changes == [] and not hasattr(op, "comment_reads")


def test_ticked_checklist_item_moves_new_work_package_to_in_progress(cfg):
    w = wp(5)
    op = FakeOpenProject([w])
    result = run(progress(cfg), op, FakeHabitica(todos=[hab_todo([True, False])]))
    assert op.status_changes == [(5, DOING, 3)]
    assert op.comments == [(5, "Started in Habitica (synced by task-connect).")]
    assert not result.errors


def test_happens_once_even_if_set_back_to_new(cfg):
    w = wp(5)
    op = FakeOpenProject([w])
    hab = FakeHabitica(todos=[hab_todo([True])])
    run(progress(cfg), op, hab)
    w.status_href = OPEN  # someone moves it back in OpenProject
    run(progress(cfg), op, hab)
    assert op.status_changes == [(5, DOING, 3)]  # not moved again
    assert len(op.comments) == 1


def test_nothing_ticked_does_nothing(cfg):
    op = FakeOpenProject([wp(5)])
    run(progress(cfg), op, FakeHabitica(todos=[hab_todo([False, False])]))
    assert op.status_changes == [] and not getattr(op, "comment_reads", 0)


def test_work_package_past_the_initial_status_is_never_moved(cfg):
    op = FakeOpenProject([wp(5, status=DOING)])
    run(progress(cfg), op, FakeHabitica(todos=[hab_todo([True])]))
    assert op.status_changes == [] and not getattr(op, "comment_reads", 0)


def test_completed_subtask_in_google_counts_as_started(cfg):
    op = FakeOpenProject([wp(5)])
    goo = FakeGoogle(tasks=[
        gtask("g1", 5),
        {"id": "s1", "parent": "g1", "title": "step", "status": "completed"},
    ])
    run(progress(cfg), op, google=goo)
    assert op.status_changes == [(5, DOING, 3)]
    assert op.comments == [(5, "Started in Google Tasks (synced by task-connect).")]


def test_open_subtask_does_not_count(cfg):
    op = FakeOpenProject([wp(5)])
    goo = FakeGoogle(tasks=[gtask("g1", 5), {"id": "s1", "parent": "g1", "title": "step", "status": "needsAction"}])
    run(progress(cfg), op, google=goo)
    assert op.status_changes == []


def test_refused_status_change_is_reported_once(cfg):
    op = FakeOpenProject([wp(5)])
    op.fail_progress = True
    hab = FakeHabitica(todos=[hab_todo([True])])
    result = run(progress(cfg), op, hab)
    assert len(result.errors) == 1 and "could not set status 'In progress'" in result.errors[0]
    assert "could not be set" in op.comments[0][1]
    result = run(progress(cfg), op, hab)  # the comment stops it from trying every run
    assert not result.errors and len(op.comments) == 1


def test_unknown_in_progress_status_is_an_error(cfg):
    op = FakeOpenProject([wp(5)])
    result = run(replace(cfg, openproject_in_progress_status="Doing"), op,
                 FakeHabitica(todos=[hab_todo([True])]))
    assert any("'Doing' not found" in e for e in result.errors)
    assert op.status_changes == []


def test_completed_task_closes_instead_of_starting(cfg):
    op = FakeOpenProject([wp(5)])
    run(progress(cfg), op, FakeHabitica(todos=[hab_todo([True], completed=True)]))
    assert [href for _, href, _ in op.status_changes] == [CLOSED]


def test_started_dry_run_changes_nothing(cfg):
    op = FakeOpenProject([wp(5)])
    run(progress(cfg), op, FakeHabitica(todos=[hab_todo([True])]), dry_run=True)
    assert op.status_changes == [] and op.comments == []


def test_a_persons_comment_starting_the_same_way_does_not_block_it(cfg):
    op = FakeOpenProject([wp(5)])
    op.comments.append((5, "Started in the morning, see notes"))
    run(progress(cfg), op, FakeHabitica(todos=[hab_todo([True])]))
    assert op.status_changes == [(5, DOING, 3)]


# ------------------------------------------------------- two-way due dates
from dataclasses import replace  # noqa: E402

from task_connect.targets import habitica_day, synced_due  # noqa: E402


def two_way(cfg):
    return replace(cfg, two_way_due_dates=True)


def two_way_run(cfg, op, hab=None, google=None, dry_run=False):
    targets = []
    if hab is not None:
        targets.append(hab_target(hab, cfg))
    if google is not None:
        targets.append(GoogleTasksTarget(google))
    for t in targets:
        t.mark_due = cfg.two_way_due_dates
    return Syncer(cfg, op, targets, dry_run=dry_run).run()


def synced_pair(cfg, due="2026-12-24", google=False):
    """A work package and its task(s) after one two-way sync."""
    w = wp(5, due_date=due)
    op = FakeOpenProject([w])
    hab = FakeHabitica()
    goo = FakeGoogle() if google else None
    two_way_run(cfg, op, hab, goo)
    return w, op, hab, goo


def test_off_by_default_the_app_date_is_overwritten(cfg):
    w = wp(5, due_date="2026-12-24")
    op = FakeOpenProject([w])
    hab = FakeHabitica()
    run(cfg, op, hab)
    task = next(iter(hab.tasks.values()))
    assert "due" not in task["notes"].split("\n")[0]  # no marker when the option is off
    task["date"] = "2026-12-30"
    run(cfg, op, hab)
    assert op.due_changes == [] and task["date"] == "2026-12-24"


def test_first_line_records_the_synced_due_date(cfg):
    _, _, hab, goo = synced_pair(two_way(cfg), google=True)
    hab_task = next(iter(hab.tasks.values()))
    goo_task = next(iter(goo.tasks_by_id.values()))
    assert hab_task["notes"].startswith("OpenProject #5 · Demo · due 2026-12-24\n")
    assert synced_due(goo_task["notes"]) == "2026-12-24"
    assert GoogleTasksTarget.linked_id(goo_task) == 5  # the link still parses


def test_date_moved_in_habitica_updates_work_package_and_google(cfg):
    c = two_way(cfg)
    w, op, hab, goo = synced_pair(c, google=True)
    hab_task = next(iter(hab.tasks.values()))
    hab_task["date"] = "2026-12-29T23:00:00.000Z"  # picked 30 Dec in the app, UTC+1
    result = two_way_run(c, op, hab, goo)
    assert op.due_changes == [(5, "2026-12-30", 3)]
    assert op.comments == [(5, "Due date moved to 2026-12-30 in Habitica (synced by task-connect).")]
    goo_task = next(iter(goo.tasks_by_id.values()))
    assert goo_task["due"].startswith("2026-12-30")
    assert synced_due(goo_task["notes"]) == synced_due(hab_task["notes"]) == "2026-12-30"
    assert not result.errors
    # Next run: everything agrees, nothing to do.
    op.due_changes, op.comments = [], []
    result = two_way_run(c, op, hab, goo)
    assert op.due_changes == [] and not result.updated[HAB] and not result.updated[GOO]


def test_date_moved_in_google_updates_work_package_and_habitica(cfg):
    c = two_way(cfg)
    w, op, hab, goo = synced_pair(c, google=True)
    next(iter(goo.tasks_by_id.values()))["due"] = "2027-01-05T00:00:00.000Z"
    two_way_run(c, op, hab, goo)
    assert w.due_date == "2027-01-05"
    assert next(iter(hab.tasks.values()))["date"] == "2027-01-05"


def test_due_date_cleared_in_the_app_clears_it_in_openproject(cfg):
    c = two_way(cfg)
    w, op, hab, _ = synced_pair(c)
    next(iter(hab.tasks.values()))["date"] = None
    two_way_run(c, op, hab)
    assert op.due_changes == [(5, None, 3)] and w.due_date is None
    assert "· no due date" in next(iter(hab.tasks.values()))["notes"].split("\n")[0]


def test_due_date_added_in_the_app(cfg):
    c = two_way(cfg)
    w, op, hab, _ = synced_pair(c, due=None)
    next(iter(hab.tasks.values()))["date"] = "2027-02-01"
    two_way_run(c, op, hab)
    assert w.due_date == "2027-02-01"


def test_date_moved_in_openproject_still_updates_the_tasks(cfg):
    c = two_way(cfg)
    w, op, hab, _ = synced_pair(c)
    w.due_date = "2027-03-01"
    two_way_run(c, op, hab)
    assert op.due_changes == []
    task = next(iter(hab.tasks.values()))
    assert task["date"] == "2027-03-01" and synced_due(task["notes"]) == "2027-03-01"


def test_moved_on_both_sides_openproject_wins(cfg, caplog):
    c = two_way(cfg)
    w, op, hab, _ = synced_pair(c)
    w.due_date = "2027-03-01"
    next(iter(hab.tasks.values()))["date"] = "2027-04-01"
    two_way_run(c, op, hab)
    assert op.due_changes == []
    assert next(iter(hab.tasks.values()))["date"] == "2027-03-01"
    assert "keeping OpenProject's" in caplog.text


def test_moved_to_different_dates_in_two_apps_openproject_wins(cfg, caplog):
    c = two_way(cfg)
    w, op, hab, goo = synced_pair(c, google=True)
    next(iter(hab.tasks.values()))["date"] = "2027-04-01"
    next(iter(goo.tasks_by_id.values()))["due"] = "2027-05-01T00:00:00.000Z"
    two_way_run(c, op, hab, goo)
    assert op.due_changes == [] and w.due_date == "2026-12-24"
    assert "different dates" in caplog.text


def test_moved_to_the_same_date_in_both_apps(cfg):
    c = two_way(cfg)
    w, op, hab, goo = synced_pair(c, google=True)
    next(iter(hab.tasks.values()))["date"] = "2027-04-01"
    next(iter(goo.tasks_by_id.values()))["due"] = "2027-04-01T00:00:00.000Z"
    two_way_run(c, op, hab, goo)
    assert op.due_changes == [(5, "2027-04-01", 3)]
    assert op.comments[0][1].startswith("Due date moved to 2027-04-01 in Google Tasks, Habitica")


def test_rejected_due_date_is_reported_once_and_does_not_loop(cfg):
    c = two_way(cfg)
    w, op, hab, _ = synced_pair(c)
    op.fail_due = True
    task = next(iter(hab.tasks.values()))
    task["date"] = "2027-04-01"
    result = two_way_run(c, op, hab)
    assert len(result.errors) == 1 and "keeping OpenProject's" in result.errors[0]
    assert task["date"] == "2026-12-24"  # OpenProject's date is put back
    result = two_way_run(c, op, hab)  # next run: nothing to retry
    assert not result.errors and not result.updated[HAB]


def test_tasks_without_the_marker_are_never_sent_back(cfg):
    # Created before the option was turned on (or the notes were edited).
    w = wp(5, due_date="2026-12-24")
    op = FakeOpenProject([w])
    hab = FakeHabitica(todos=[{"id": "a", "alias": "op-5", "text": "Task", "priority": 1,
                               "notes": "OpenProject #5 · Demo\n", "date": "2027-01-01"}])
    two_way_run(two_way(cfg), op, hab)
    assert op.due_changes == []
    assert hab.tasks["a"]["date"] == "2026-12-24"
    assert synced_due(hab.tasks["a"]["notes"]) == "2026-12-24"  # marker added for next time


def test_dry_run_changes_nothing(cfg):
    c = two_way(cfg)
    w, op, hab, _ = synced_pair(c)
    next(iter(hab.tasks.values()))["date"] = "2027-04-01"
    hab.updated.clear()
    two_way_run(c, FakeOpenProject([wp(5, due_date="2026-12-24")]), hab, dry_run=True)
    assert op.due_changes == [] and hab.updated == []


def test_completed_task_closes_without_touching_the_date(cfg):
    c = two_way(cfg)
    w, op, hab, _ = synced_pair(c)
    task = next(iter(hab.tasks.values()))
    task["date"], task["completed"] = "2027-04-01", True
    two_way_run(c, op, hab)
    assert op.due_changes == [] and op.status_changes


def test_habitica_day_rounds_to_the_nearest_utc_midnight():
    assert habitica_day(None) is None
    assert habitica_day("2026-12-30") == "2026-12-30"
    assert habitica_day("2026-12-30T00:00:00.000Z") == "2026-12-30"   # written by this tool
    assert habitica_day("2026-12-29T23:00:00.000Z") == "2026-12-30"   # picked in Berlin
    assert habitica_day("2026-12-30T05:00:00.000Z") == "2026-12-30"   # picked in New York
    assert habitica_day("2026-12-29T13:00:00.000Z") == "2026-12-30"   # picked in Auckland (UTC+11)


def test_started_and_due_date_moved_in_the_same_run(cfg):
    # Both features patch the work package; the second patch must use the new lock version.
    c = replace(two_way(cfg), openproject_in_progress_status="In progress")
    w, op, hab, _ = synced_pair(c)
    task = next(iter(hab.tasks.values()))
    task["date"] = "2027-04-01"
    task["checklist"] = [{"id": "c1", "text": "step", "completed": True}]
    result = two_way_run(c, op, hab)
    assert op.status_changes == [(5, DOING, 3)]
    assert op.due_changes == [(5, "2027-04-01", 4)]
    assert w.status_href == DOING and w.due_date == "2027-04-01"
    assert not result.errors


# ------------------------------------------------------ children as steps
def kids(cfg):
    return replace(cfg, sync_children=True)


def checklist(hab):
    todo = next(t for t in hab.tasks.values() if t.get("alias") == "op-5")
    return [(i["text"], i["completed"]) for i in todo.get("checklist", [])]


def subtasks(goo, parent="g1"):
    return sorted((t["title"], t["status"], t["notes"].split("\n")[0])
                  for t in goo.tasks_by_id.values() if t.get("parent") == parent)


def family(*child_states):
    """Parent #5 and children #51, #52, ... (open unless CLOSED is given)."""
    parent = wp(5, "Release")
    children = [wp(51 + i, f"Step {i + 1}", status=st, parent_id=5) for i, st in enumerate(child_states)]
    return parent, children


def test_children_are_off_unless_configured(cfg):
    parent, children = family(OPEN)
    op = FakeOpenProject([parent], all_wps=[parent, *children])
    hab = FakeHabitica()
    run(cfg, op, hab)
    assert "checklist" not in hab.created[0] and not hasattr(op, "children_reads")


def test_new_task_gets_its_open_children_as_steps(cfg):
    parent, children = family(OPEN, CLOSED, OPEN)
    op = FakeOpenProject([parent], all_wps=[parent, *children])
    hab, goo = FakeHabitica(), FakeGoogle()
    run(kids(cfg), op, hab, goo)
    assert hab.created[0]["checklist"] == [{"text": "Step 1 [#51]"}, {"text": "Step 3 [#53]"}]
    parent_task = next(t for t in goo.tasks_by_id.values() if not t.get("parent"))
    added = [t["title"] for t in goo.inserted if t is not goo.inserted[0]]
    assert added == ["Step 3", "Step 1"]  # last first: Google shows the newest subtask on top
    assert subtasks(goo, parent_task["id"]) == [
        ("Step 1", "needsAction", "OpenProject #51"), ("Step 3", "needsAction", "OpenProject #53")]


def habitica_with_steps(*items):
    todo = hab_todo(**{"checklist": [{"id": f"c{i}", "text": text, "completed": done}
                                     for i, (text, done) in enumerate(items)]})
    return FakeHabitica(todos=[todo])


def hab_todo_plain(**kw):
    return {"id": "a", "alias": "op-5", "text": "Release", "priority": 1,
            "notes": "OpenProject #5 · Demo\nhttps://op.example/work_packages/5", **kw}


def test_ticking_a_step_closes_the_child_and_unlinks_the_step(cfg):
    parent, children = family(OPEN, OPEN)
    op = FakeOpenProject([parent], all_wps=[parent, *children])
    hab = FakeHabitica(todos=[hab_todo_plain(checklist=[
        {"id": "c1", "text": "Step 1 [#51]", "completed": True},
        {"id": "c2", "text": "Step 2 [#52]", "completed": False}])])
    result = run(kids(cfg), op, hab)
    assert op.status_changes == [(51, CLOSED, 3)]
    assert op.comments == [(51, "Completed in Habitica (synced by task-connect).")]
    assert checklist(hab) == [("Step 1", True), ("Step 2 [#52]", False)]
    assert result.closed_in_openproject == [51] and not result.errors
    run(kids(cfg), op, hab)  # nothing more to do
    assert len(op.status_changes) == 1 and checklist(hab) == [("Step 1", True), ("Step 2 [#52]", False)]


def test_closing_the_child_in_openproject_ticks_the_step(cfg):
    parent, children = family(CLOSED)
    op = FakeOpenProject([parent], all_wps=[parent, *children])
    hab = FakeHabitica(todos=[hab_todo_plain(checklist=[{"id": "c1", "text": "Step 1 [#51]", "completed": False}])])
    goo = FakeGoogle(tasks=[gtask("g1", 5, title="Release"),
                            {"id": "s1", "parent": "g1", "title": "Step 1", "status": "needsAction",
                             "notes": "OpenProject #51\nhttps://op.example/work_packages/51"}])
    run(kids(cfg), op, hab, goo)
    assert checklist(hab) == [("Step 1", True)]
    assert subtasks(goo) == [("Step 1", "completed", "[done] OpenProject #51")]
    assert op.status_changes == []


def test_a_step_ticked_in_one_app_is_ticked_in_the_other_in_the_same_run(cfg):
    parent, children = family(OPEN)
    op = FakeOpenProject([parent], all_wps=[parent, *children])
    hab = FakeHabitica(todos=[hab_todo_plain(checklist=[{"id": "c1", "text": "Step 1 [#51]", "completed": False}])])
    goo = FakeGoogle(tasks=[gtask("g1", 5, title="Release"),
                            {"id": "s1", "parent": "g1", "title": "Step 1", "status": "completed",
                             "notes": "OpenProject #51\nhttps://op.example/work_packages/51"}])
    run(kids(cfg), op, hab, goo)
    assert op.status_changes == [(51, CLOSED, 3)]
    assert op.comments == [(51, "Completed in Google Tasks (synced by task-connect).")]
    assert checklist(hab) == [("Step 1", True)]
    assert subtasks(goo) == [("Step 1", "completed", "[done] OpenProject #51")]


def test_reopened_child_gets_a_fresh_step(cfg):
    parent, children = family(OPEN)
    op = FakeOpenProject([parent], all_wps=[parent, *children])
    hab = FakeHabitica(todos=[hab_todo_plain(checklist=[{"id": "c1", "text": "Step 1", "completed": True}])])
    run(kids(cfg), op, hab)  # the old, unlinked step is left alone
    assert checklist(hab) == [("Step 1", True), ("Step 1 [#51]", False)]
    assert op.status_changes == []


def test_added_renamed_and_removed_children_update_the_steps(cfg):
    parent = wp(5, "Release")
    children = [wp(51, "Step one, renamed", parent_id=5), wp(53, "New step", parent_id=5)]
    op = FakeOpenProject([parent], all_wps=[parent, *children])
    hab = FakeHabitica(todos=[hab_todo_plain(checklist=[
        {"id": "c1", "text": "Step 1 [#51]", "completed": False},
        {"id": "c2", "text": "Gone [#52]", "completed": False},   # no longer a child
        {"id": "c3", "text": "My own note #4", "completed": False}])])  # not a step: kept
    goo = FakeGoogle(tasks=[gtask("g1", 5, title="Release"),
                            {"id": "s1", "parent": "g1", "title": "Step 1", "status": "needsAction",
                             "notes": "OpenProject #51\nhttps://op.example/work_packages/51"},
                            {"id": "s2", "parent": "g1", "title": "Gone", "status": "needsAction",
                             "notes": "OpenProject #52\nhttps://op.example/work_packages/52"}])
    result = run(kids(cfg), op, hab, goo)
    assert checklist(hab) == [("Step one, renamed [#51]", False), ("My own note #4", False), ("New step [#53]", False)]
    assert subtasks(goo) == [("New step", "needsAction", "OpenProject #53"),
                             ("Step one, renamed", "needsAction", "OpenProject #51")]
    assert result.updated[HAB] == [5] and result.updated[GOO] == [5]


def test_a_child_on_your_own_list_is_only_a_step(cfg):
    parent, (child,) = family(OPEN)
    op = FakeOpenProject([parent, child])  # the child is assigned to you too
    hab = FakeHabitica(todos=[hab_todo_plain(), hab_todo(id="b", alias="op-51")])  # its old task
    result = run(kids(cfg), op, hab)
    assert [t["alias"] for t in hab.tasks.values()] == ["op-5"]
    assert checklist(hab) == [("Step 1 [#51]", False)]
    assert result.removed[HAB] == [51] and not result.created[HAB]
    assert op.lookups == []  # known to be a step: no lookup, and not counted by the safety brake


def test_children_moving_to_steps_do_not_trip_the_safety_brake(cfg):
    parent = wp(5, "Release")
    children = [wp(51 + i, f"Step {i}", parent_id=5) for i in range(15)]
    op = FakeOpenProject([parent, *children])
    hab = FakeHabitica(todos=[hab_todo_plain(), *[hab_todo(id=f"k{c.id}", alias=f"op-{c.id}") for c in children]])
    result = run(kids(cfg), op, hab)  # 15 > MAX_REMOVALS, but these are expected
    assert len(result.removed[HAB]) == 15 and len(checklist(hab)) == 15


def test_only_one_level_the_child_of_a_step_keeps_its_own_task(cfg):
    a, b = wp(5, "Release"), wp(51, "Step", parent_id=5)
    c = wp(60, "Sub-step", parent_id=51)
    op = FakeOpenProject([a, b, c])
    hab = FakeHabitica()
    run(kids(cfg), op, hab)
    assert sorted(t["alias"] for t in hab.tasks.values()) == ["op-5", "op-60"]
    assert hab.get_task("op-5")["checklist"] == [{"text": "Step [#51]"}]


def test_failing_to_read_children_leaves_steps_alone(cfg):
    parent, children = family(OPEN)
    op = FakeOpenProject([parent], all_wps=[parent, *children])
    op.fail_children = True
    hab = FakeHabitica(todos=[hab_todo_plain(checklist=[{"id": "c1", "text": "Step 1 [#51]", "completed": False}])])
    result = run(kids(cfg), op, hab)
    assert checklist(hab) == [("Step 1 [#51]", False)]
    assert len(result.errors) == 1 and "steps not synced" in result.errors[0]


def test_refused_child_close_keeps_the_step_ticked_for_the_next_run(cfg):
    parent, children = family(OPEN)
    op = FakeOpenProject([parent], all_wps=[parent, *children], fail_status=True)
    hab = FakeHabitica(todos=[hab_todo_plain(checklist=[{"id": "c1", "text": "Step 1 [#51]", "completed": True}])])
    result = run(kids(cfg), op, hab)
    assert len(result.errors) == 1 and "#51" in result.errors[0]
    assert checklist(hab) == [("Step 1 [#51]", True)]


def test_dry_run_changes_no_steps(cfg):
    parent, children = family(OPEN, CLOSED)
    op = FakeOpenProject([parent], all_wps=[parent, *children])
    hab = FakeHabitica(todos=[hab_todo_plain(checklist=[
        {"id": "c1", "text": "Step 1 [#51]", "completed": True},
        {"id": "c2", "text": "Step 2 [#52]", "completed": False}])])
    run(kids(cfg), op, hab, dry_run=True)
    assert op.status_changes == [] and not getattr(hab, "checklist_calls", [])


def test_a_ticked_step_also_counts_as_started(cfg):
    parent, children = family(CLOSED, OPEN)
    op = FakeOpenProject([parent], all_wps=[parent, *children])
    hab = FakeHabitica(todos=[hab_todo_plain(checklist=[
        {"id": "c1", "text": "Step 1", "completed": True},
        {"id": "c2", "text": "Step 2 [#52]", "completed": False}])])
    run(progress(kids(cfg)), op, hab)
    assert op.status_changes == [(5, DOING, 3)]


# ------------------------------------------------------------ overdue tasks
from datetime import date  # noqa: E402

from task_connect.targets import overdue_difficulty  # noqa: E402

TODAY = date(2026, 12, 22)


def run_overdue(cfg, op, hab, setting, today=TODAY):
    target = HabiticaTarget(hab, cfg.alias_prefix, cfg.priority_map, cfg.score_on_openproject_close,
                            overdue_difficulty=setting, today=lambda: today)
    return Syncer(cfg, op, [target]).run()


def test_overdue_is_off_unless_configured(cfg):
    op = FakeOpenProject([wp(5, due_date="2026-12-01")])
    hab = FakeHabitica()
    run_overdue(cfg, op, hab, None)
    assert hab.created[0]["priority"] == 1  # Normal -> easy, however late


def test_overdue_task_is_created_harder(cfg):
    op = FakeOpenProject([wp(5, due_date="2026-12-21")])
    hab = FakeHabitica()
    run_overdue(cfg, op, hab, ("set", 2.0))
    assert hab.created[0]["priority"] == 2


def test_due_today_or_later_is_not_overdue(cfg):
    op = FakeOpenProject([wp(5, due_date="2026-12-22"), wp(6, due_date="2027-01-05"), wp(7)])
    hab = FakeHabitica()
    run_overdue(cfg, op, hab, ("set", 2.0))
    assert [c["priority"] for c in hab.created] == [1, 1, 1]


def test_becomes_overdue_then_back_to_normal(cfg):
    w = wp(5, due_date="2026-12-21")
    op = FakeOpenProject([w])
    hab = FakeHabitica(todos=[{"id": "a", "alias": "op-5", "text": "Task", "priority": 1, "date": "2026-12-21",
                               "notes": "OpenProject #5 · Demo\nhttps://op.example/work_packages/5"}])
    result = run_overdue(cfg, op, hab, ("up", 1))
    assert hab.updated == [("a", {"priority": 1.5})] and result.updated[HAB] == [5]
    run_overdue(cfg, op, hab, ("up", 1))  # nothing more while it stays overdue
    assert len(hab.updated) == 1
    w.due_date = "2027-01-10"  # moved into the future in OpenProject
    run_overdue(cfg, op, hab, ("up", 1))
    assert hab.updated[-1] == ("a", {"date": "2027-01-10", "priority": 1})


def test_the_next_day_it_turns_overdue(cfg):
    op = FakeOpenProject([wp(5, due_date="2026-12-22")])
    hab = FakeHabitica()
    run_overdue(cfg, op, hab, ("set", 2.0))
    run_overdue(cfg, op, hab, ("set", 2.0), today=date(2026, 12, 23))
    assert hab.updated == [("new-1", {"priority": 2.0})]


def test_malformed_due_date_keeps_the_normal_difficulty(cfg):
    target = HabiticaTarget(FakeHabitica(), overdue_difficulty=("set", 2.0), today=lambda: TODAY)
    assert target.difficulty(wp(5, due_date="soon")) == 1


def test_overdue_difficulty_steps_and_caps():
    assert overdue_difficulty(0.1, ("up", 1)) == 1.0
    assert overdue_difficulty(1, ("up", 2)) == 2.0
    assert overdue_difficulty(1.5, ("up", 3)) == 2.0  # capped at hard
    assert overdue_difficulty(1.5, ("set", 1.0)) == 1.5  # never lowered
    assert overdue_difficulty(1.2, ("up", 1)) == 1.5  # custom PRIORITY_MAP value


def test_google_tasks_are_unchanged_when_overdue(cfg):
    op = FakeOpenProject([wp(5, due_date="2026-12-01")])
    goo = FakeGoogle()
    targets = [GoogleTasksTarget(goo)]
    Syncer(replace(cfg, overdue_difficulty=("set", 2.0)), op, targets).run()
    assert "priority" not in goo.inserted[0]


def test_tz_decides_which_day_is_today(cfg, monkeypatch):
    import datetime as real
    import task_connect.targets as targets_module

    class Frozen(real.datetime):
        @classmethod
        def now(cls, tz=None):  # 22 Dec, 20:00 UTC: already 23 Dec in Auckland
            return real.datetime(2026, 12, 22, 20, 0, tzinfo=real.timezone.utc).astimezone(tz)

    monkeypatch.setattr(targets_module, "datetime", Frozen)
    w = wp(5, due_date="2026-12-22")
    for tz, expected in (("UTC", 1), ("Pacific/Auckland", 2)):
        hab = HabiticaTarget(FakeHabitica(), overdue_difficulty=("set", 2.0), tz=tz)
        assert hab.difficulty(w) == expected, tz


# ---------------------------------------------------------- comments in notes
from task_connect.openproject import Comment  # noqa: E402

ME, JANE = "/api/v3/users/1", "/api/v3/users/2"


def comment(text, when, user=JANE, name="Jane Doe"):
    return Comment(text=text, created_at=when, user_href=user, user_name=name)


def with_comments(cfg, mode="latest"):
    return replace(cfg, sync_comments=mode)


def notes_of(hab):
    return next(iter(hab.tasks.values()))["notes"]


def test_comments_are_off_unless_configured(cfg):
    op = FakeOpenProject([wp(5)])
    op.activities = {5: [comment("Hi", "2026-12-21T10:00:00Z")]}
    hab = FakeHabitica()
    run(cfg, op, hab)
    assert "Comments" not in hab.created[0]["notes"] and op.activity_reads == []


def test_latest_comment_by_someone_else_is_shown_under_the_description(cfg):
    w = replace(wp(5, description="Details"), updated_at="2026-12-22T08:00:00Z")
    op = FakeOpenProject([w])
    op.activities = {5: [
        comment("First  question\nwith lines", "2026-12-20T10:00:00Z"),
        comment("My reply", "2026-12-20T11:00:00Z", user=ME, name="Me"),
        comment("Completed in Habitica (synced by task-connect).", "2026-12-20T12:00:00Z", user="/api/v3/users/9"),
        comment("Can you check the logo?", "2026-12-21T09:30:00Z", user="/api/v3/users/3", name="Sam Roe"),
    ]}
    hab, goo = FakeHabitica(), FakeGoogle()
    run(with_comments(cfg), op, hab, goo)
    expected_tail = ("Details\n\n--- Comments · checked 2026-12-22T08:00:00Z ---\n"
                     "Sam Roe, 2026-12-21: Can you check the logo?\n(1 earlier comment in OpenProject)")
    assert hab.created[0]["notes"].endswith(expected_tail)
    assert goo.inserted[0]["notes"].endswith(expected_tail)
    assert goo.inserted[0]["notes"].startswith("OpenProject #5 · Demo\n")
    assert op.activity_reads == [5]  # once for both apps


def test_unchanged_work_package_makes_no_activity_request(cfg):
    w = replace(wp(5), updated_at="2026-12-22T08:00:00Z")
    op = FakeOpenProject([w])
    op.activities = {5: [comment("Hello", "2026-12-21T09:30:00Z")]}
    hab = FakeHabitica()
    run(with_comments(cfg), op, hab)
    run(with_comments(cfg), op, hab)
    assert op.activity_reads == [5] and hab.updated == []
    op.activities = {5: [*op.activities[5], comment("New one", "2026-12-22T09:00:00Z")]}
    w.updated_at = "2026-12-22T09:00:01Z"  # a comment updates the work package
    run(with_comments(cfg), op, hab)
    assert op.activity_reads == [5, 5]
    assert "Jane Doe, 2026-12-22: New one\n(1 earlier comment in OpenProject)" in notes_of(hab)
    assert [list(f) for _, f in hab.updated] == [["notes"]]


def test_no_comments_from_others_yet(cfg):
    op = FakeOpenProject([replace(wp(5), updated_at="2026-12-22T08:00:00Z")])
    op.activities = {5: [comment("Note to self", "2026-12-21T09:30:00Z", user=ME)]}
    hab = FakeHabitica()
    run(with_comments(cfg), op, hab)
    assert hab.created[0]["notes"].endswith("---\nNo comments from others yet.")


def test_long_comments_are_cut(cfg):
    op = FakeOpenProject([replace(wp(5), updated_at="t1")])
    op.activities = {5: [comment("x" * 500, "2026-12-21T09:30:00Z")]}
    hab = FakeHabitica()
    run(with_comments(cfg), op, hab)
    last = hab.created[0]["notes"].splitlines()[-1]
    assert last == "Jane Doe, 2026-12-21: " + "x" * 300 + "…"


def test_count_counts_comments_since_your_last_reply(cfg):
    op = FakeOpenProject([replace(wp(5), updated_at="t1"), replace(wp(6), updated_at="t1")])
    op.activities = {
        5: [comment("a", "2026-12-20T10:00:00Z"), comment("reply", "2026-12-20T11:00:00Z", user=ME),
            comment("b", "2026-12-21T10:00:00Z"), comment("c", "2026-12-21T11:00:00Z")],
        6: [comment("only one", "2026-12-21T10:00:00Z")],
    }
    hab = FakeHabitica()
    run(with_comments(cfg, "count"), op, hab)
    tails = [c["notes"].splitlines()[-1] for c in hab.created]
    assert tails == ["2 comments from others since your last comment.", "1 comment from others so far."]


def test_failed_comment_read_keeps_the_notes(cfg):
    w = replace(wp(5), updated_at="t1")
    op = FakeOpenProject([w])
    op.activities = {5: [comment("Hello", "2026-12-21T09:30:00Z")]}
    hab = FakeHabitica()
    run(with_comments(cfg), op, hab)
    w.updated_at = "t2"
    op.fail_activities = True
    result = run(with_comments(cfg), op, hab)
    assert "Jane Doe, 2026-12-21: Hello" in notes_of(hab) and hab.updated == []
    assert not result.errors  # a warning only: the rest of the sync goes on


def test_turning_comments_off_removes_the_section(cfg):
    op = FakeOpenProject([replace(wp(5), updated_at="t1")])
    op.activities = {5: [comment("Hello", "2026-12-21T09:30:00Z")]}
    hab = FakeHabitica()
    run(with_comments(cfg), op, hab)
    run(cfg, op, hab)
    assert "Comments" not in notes_of(hab)


def test_comment_text_is_never_logged(cfg, caplog):
    caplog.set_level("DEBUG")
    op = FakeOpenProject([replace(wp(5), updated_at="t1")])
    op.activities = {5: [comment("SECRET-PLAN", "2026-12-21T09:30:00Z", name="Jane Doe")]}
    run(with_comments(cfg), op, FakeHabitica(), FakeGoogle())
    assert "SECRET-PLAN" not in caplog.text and "Jane" not in caplog.text
