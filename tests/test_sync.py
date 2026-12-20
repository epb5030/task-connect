from __future__ import annotations

import pytest

from task_connect.config import Config
from task_connect.http import ApiError
from task_connect.openproject import WorkPackage
from task_connect.sync import Syncer

OPEN = "/api/v3/statuses/1"
CLOSED = "/api/v3/statuses/12"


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
    )


class FakeOpenProject:
    def __init__(self, open_wps, all_wps=None):
        self.open_wps = open_wps
        self.all_wps = {w.id: w for w in (all_wps or open_wps)}
        self.status_changes = []
        self.comments = []

    def list_work_packages(self, filters=None, project=None):
        return list(self.open_wps)

    def get_work_package(self, wp_id):
        return self.all_wps.get(wp_id)

    def statuses(self):
        return {
            OPEN: {"name": "New", "isClosed": False, "_links": {"self": {"href": OPEN}}},
            CLOSED: {"name": "Closed", "isClosed": True, "_links": {"self": {"href": CLOSED}}},
        }

    def status_by_name(self, name):
        return next((s for s in self.statuses().values() if s["name"].lower() == name.lower()), None)

    def is_closed(self, w):
        return self.statuses()[w.status_href]["isClosed"]

    def set_status(self, w, href):
        self.status_changes.append((w.id, href, w.lock_version))

    def add_comment(self, wp_id, text):
        self.comments.append((wp_id, text))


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


@pytest.fixture
def cfg():
    return Config(
        openproject_url="https://op.example",
        openproject_api_key="k",
        habitica_user_id="u",
        habitica_api_token="t",
    )


def run(cfg, op, hab, dry_run=False):
    return Syncer(cfg, op, hab, dry_run=dry_run).run()


def test_creates_todo_for_new_work_package(cfg):
    op = FakeOpenProject([wp(5, "Write report", due_date="2026-12-24", priority="High", description="Details")])
    hab = FakeHabitica()
    result = run(cfg, op, hab)
    assert result.created == [5]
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
    # Habitica returns the date as a full timestamp.
    task = next(iter(hab.tasks.values()))
    task["date"] = "2026-12-24T00:00:00.000Z"
    result = run(cfg, op, hab)
    assert result.created == [] and result.updated == []


def test_updates_changed_subject(cfg):
    hab = FakeHabitica(todos=[{"id": "a", "alias": "op-5", "text": "Old", "notes": "", "priority": 1}])
    result = run(cfg, FakeOpenProject([wp(5, "New title")]), hab)
    assert result.updated == [5]
    assert hab.tasks["a"]["text"] == "New title"


def test_completed_in_habitica_closes_work_package(cfg):
    op = FakeOpenProject([wp(5, lock_version=7)])
    hab = FakeHabitica(completed=[{"id": "a", "alias": "op-5", "text": "Task", "completed": True}])
    result = run(cfg, op, hab)
    assert result.closed_in_openproject == [5]
    assert op.status_changes == [(5, CLOSED, 7)]
    assert op.comments and op.comments[0][0] == 5
    assert hab.tasks["a"]["alias"].startswith("op-5-done-")


def test_closed_in_openproject_checks_off_todo(cfg):
    op = FakeOpenProject([], all_wps=[wp(5, status=CLOSED)])
    hab = FakeHabitica(todos=[{"id": "a", "alias": "op-5", "text": "Task"}])
    result = run(cfg, op, hab)
    assert result.completed_in_habitica == [5]
    assert hab.scored == ["a"]
    assert hab.tasks["a"]["alias"].startswith("op-5-done-")


def test_closed_in_openproject_deletes_when_scoring_disabled(cfg):
    cfg.score_on_openproject_close = False
    op = FakeOpenProject([], all_wps=[wp(5, status=CLOSED)])
    hab = FakeHabitica(todos=[{"id": "a", "alias": "op-5", "text": "Task"}])
    result = run(cfg, op, hab)
    assert result.removed_from_habitica == [5]
    assert hab.deleted == ["a"]


def test_deleted_or_reassigned_work_package_removes_todo(cfg):
    op = FakeOpenProject([], all_wps=[wp(6)])  # 6 is open but no longer matches the filter; 5 is gone
    hab = FakeHabitica(todos=[
        {"id": "a", "alias": "op-5", "text": "x"},
        {"id": "b", "alias": "op-6", "text": "y"},
    ])
    result = run(cfg, op, hab)
    assert sorted(result.removed_from_habitica) == [5, 6]
    assert hab.tasks == {}


def test_reopened_work_package_gets_new_todo(cfg):
    op = FakeOpenProject([wp(5)])
    hab = FakeHabitica(completed=[{"id": "a", "alias": "op-5", "completed": True}])
    run(cfg, op, hab)  # closes the work package and archives the alias
    op.status_changes.clear()
    result = run(cfg, op, hab)  # work package is open again
    assert result.created == [5]
    assert op.status_changes == []


def test_unlinked_habitica_todos_are_ignored(cfg):
    hab = FakeHabitica(todos=[
        {"id": "a", "text": "Buy milk"},
        {"id": "b", "alias": "op-5-done-123", "text": "old"},
    ])
    result = run(cfg, FakeOpenProject([]), hab)
    assert result.removed_from_habitica == [] and hab.deleted == []


def test_alias_held_by_old_completed_todo(cfg):
    """An old completed To-Do not in Habitica's last-30 list still owns the alias."""
    op = FakeOpenProject([wp(5)])
    hab = FakeHabitica(completed=[{"id": "a", "alias": "op-5", "completed": True}])
    hab.completed_todos = lambda: []
    result = run(cfg, op, hab)
    assert result.closed_in_openproject == [5]
    assert result.created == []


def test_dry_run_changes_nothing(cfg):
    op = FakeOpenProject([wp(5), wp(6)], all_wps=[wp(5), wp(6), wp(7, status=CLOSED)])
    hab = FakeHabitica(
        todos=[{"id": "c", "alias": "op-7", "text": "x"}],
        completed=[{"id": "b", "alias": "op-6", "completed": True}],
    )
    result = run(cfg, op, hab, dry_run=True)
    assert result.created == [5]
    assert result.closed_in_openproject == [6]
    assert result.completed_in_habitica == [7]
    assert hab.created == hab.updated == hab.scored == hab.deleted == []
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
    assert result.created == [6]
    assert len(result.errors) == 1


def test_titles_hidden_from_log_when_disabled(cfg, caplog):
    cfg.log_task_titles = False
    caplog.set_level("INFO")
    run(cfg, FakeOpenProject([wp(5, "Secret merger plan")]), FakeHabitica())
    assert "#5" in caplog.text
    assert "Secret merger plan" not in caplog.text


def test_titles_logged_by_default(cfg, caplog):
    caplog.set_level("INFO")
    run(cfg, FakeOpenProject([wp(5, "Write report")]), FakeHabitica())
    assert "Write report" in caplog.text
