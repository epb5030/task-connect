"""Checks that the API clients send the requests the two APIs expect."""

from __future__ import annotations

import json
from urllib.parse import parse_qs, urlparse

import pytest
import requests

from task_connect.config import Config, ConfigError
from task_connect.habitica import HabiticaClient
from task_connect.http import ApiError, SignInError
from task_connect.openproject import OpenProjectClient


class FakeResponse:
    def __init__(self, status=200, body=None, headers=None):
        self.status_code = status
        self._body = body
        self.headers = headers or {}
        self.content = b"" if body is None else json.dumps(body).encode()
        self.text = self.content.decode()

    @property
    def ok(self):
        return 200 <= self.status_code < 400

    def json(self):
        if self._body is None:
            raise ValueError("no body")
        return self._body


class FakeSession(requests.Session):
    def __init__(self, responses):
        super().__init__()
        self.responses = list(responses)
        self.calls = []

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        return self.responses.pop(0)


def wp_json(id, status="/api/v3/statuses/1"):
    return {
        "id": id,
        "subject": f"WP {id}",
        "description": {"raw": "desc"},
        "dueDate": "2026-12-31",
        "lockVersion": 2,
        "_links": {
            "status": {"href": status, "title": "New"},
            "priority": {"title": "High"},
            "project": {"title": "Demo"},
        },
    }


def test_openproject_lists_with_default_filters_and_pages():
    session = FakeSession([
        FakeResponse(body={"total": 2, "_embedded": {"elements": [wp_json(1)]}}),
        FakeResponse(body={"total": 2, "_embedded": {"elements": [wp_json(2)]}}),
    ])
    op = OpenProjectClient("https://op.example/", "secret", session=session)
    wps = op.list_work_packages()
    assert [w.id for w in wps] == [1, 2]
    assert session.auth == ("apikey", "secret")
    method, url, kwargs = session.calls[0]
    assert url == "https://op.example/api/v3/work_packages"
    filters = json.loads(kwargs["params"]["filters"])
    assert {"assignee": {"operator": "=", "values": ["me"]}} in filters
    assert session.calls[1][2]["params"]["offset"] == 2
    w = wps[0]
    assert (w.priority, w.project, w.due_date, w.lock_version) == ("High", "Demo", "2026-12-31", 2)
    assert w.url == "https://op.example/work_packages/1"


def test_openproject_project_scope_and_status_patch():
    session = FakeSession([
        FakeResponse(body={"total": 1, "_embedded": {"elements": [wp_json(9)]}}),
        FakeResponse(body={}),
    ])
    op = OpenProjectClient("https://op.example", "k", session=session)
    [w] = op.list_work_packages(project="demo")
    assert session.calls[0][1] == "https://op.example/api/v3/projects/demo/work_packages"
    op.set_status(w, "/api/v3/statuses/12")
    method, url, kwargs = session.calls[1]
    assert method == "PATCH" and url.endswith("/work_packages/9")
    assert kwargs["json"] == {"lockVersion": 2, "_links": {"status": {"href": "/api/v3/statuses/12"}}}


def test_openproject_404_returns_none_and_errors_raise():
    session = FakeSession([
        FakeResponse(status=404, body={"message": "nope"}),
        FakeResponse(status=422, body={"message": "Status is invalid"}),
    ])
    op = OpenProjectClient("https://op.example", "k", session=session)
    assert op.get_work_package(1) is None
    with pytest.raises(ApiError, match="Status is invalid"):
        op.add_comment(1, "hi")


def test_habitica_headers_and_create():
    session = FakeSession([FakeResponse(status=201, body={"success": True, "data": {"id": "t1"}})])
    hab = HabiticaClient("user-1", "token-1", session=session)
    task = hab.create_todo(text="Hi", alias="op-1")
    assert task == {"id": "t1"}
    assert session.headers["x-api-user"] == "user-1"
    assert session.headers["x-api-key"] == "token-1"
    assert session.headers["x-client"] == "user-1-task-connect"
    method, url, kwargs = session.calls[0]
    assert (method, url) == ("POST", "https://habitica.com/api/v3/tasks/user")
    assert kwargs["json"] == {"type": "todo", "text": "Hi", "alias": "op-1"}


def test_habitica_retries_on_rate_limit(monkeypatch):
    monkeypatch.setattr("task_connect.http.time.sleep", lambda s: None)
    session = FakeSession([
        FakeResponse(status=429, body={"success": False}, headers={"Retry-After": "5"}),
        FakeResponse(body={"success": True, "data": []}),
    ])
    hab = HabiticaClient("u", "t", session=session)
    assert hab.todos() == []
    assert len(session.calls) == 2


def test_habitica_error_raises():
    session = FakeSession([FakeResponse(status=401, body={"success": False, "message": "Missing auth"})])
    with pytest.raises(ApiError, match="Missing auth"):
        HabiticaClient("u", "t", session=session).todos()


def test_config_from_env(monkeypatch):
    for k, v in {
        "OPENPROJECT_URL": "https://op.example/",
        "OPENPROJECT_API_KEY": "k",
        "HABITICA_USER_ID": "u",
        "HABITICA_API_TOKEN": "t",
        "OPENPROJECT_FILTERS": '[{"status":{"operator":"o","values":[]}}]',
        "PRIORITY_MAP": '{"High": 2}',
        "SCORE_ON_OPENPROJECT_CLOSE": "no",
    }.items():
        monkeypatch.setenv(k, v)
    cfg = Config.from_env()
    assert cfg.openproject_url == "https://op.example"
    assert cfg.openproject_filters == [{"status": {"operator": "o", "values": []}}]
    assert cfg.priority_map["high"] == 2
    assert cfg.score_on_openproject_close is False


def test_config_missing(monkeypatch):
    for k in ("OPENPROJECT_URL", "OPENPROJECT_API_KEY", "HABITICA_USER_ID", "HABITICA_API_TOKEN"):
        monkeypatch.delenv(k, raising=False)
    with pytest.raises(ConfigError, match="OPENPROJECT_URL"):
        Config.from_env()


# -------------------------------------------------------------- Google Tasks
from task_connect.google_tasks import GoogleTasksClient  # noqa: E402

TOKEN = FakeResponse(body={"access_token": "at1", "expires_in": 3600})


def test_google_refreshes_token_and_pages_tasks():
    session = FakeSession([
        TOKEN,
        FakeResponse(body={"items": [{"id": "a"}], "nextPageToken": "p2"}),
        FakeResponse(body={"items": [{"id": "b"}]}),
    ])
    g = GoogleTasksClient("cid", "csecret", "rtok", session=session)
    assert [t["id"] for t in g.tasks("L1")] == ["a", "b"]
    method, url, kwargs = session.calls[0]
    assert (method, url) == ("POST", "https://oauth2.googleapis.com/token")
    assert kwargs["data"]["refresh_token"] == "rtok"
    _, url, kwargs = session.calls[1]
    assert url == "https://tasks.googleapis.com/tasks/v1/lists/L1/tasks"
    assert kwargs["headers"]["Authorization"] == "Bearer at1"
    assert kwargs["params"]["showCompleted"] == "true" and kwargs["params"]["showHidden"] == "true"
    assert session.calls[2][2]["params"]["pageToken"] == "p2"
    assert len([c for c in session.calls if "oauth2" in c[1]]) == 1  # token reused


def test_google_retries_once_with_new_token_on_401():
    session = FakeSession([
        TOKEN,
        FakeResponse(status=401, body={"error": {"message": "expired"}}),
        FakeResponse(body={"access_token": "at2", "expires_in": 3600}),
        FakeResponse(body={"id": "t1"}),
    ])
    g = GoogleTasksClient("cid", "cs", "rt", session=session)
    assert g.patch_task("L1", "t1", status="completed") == {"id": "t1"}
    method, url, kwargs = session.calls[3]
    assert method == "PATCH" and url.endswith("/lists/L1/tasks/t1")
    assert kwargs["headers"]["Authorization"] == "Bearer at2"
    assert kwargs["json"] == {"status": "completed"}


def test_google_revoked_refresh_token_explains_fix():
    session = FakeSession([FakeResponse(status=400, body={"error": "invalid_grant"})])
    with pytest.raises(SignInError) as e:
        GoogleTasksClient("c", "s", "r", session=session).task_lists()
    text = str(e.value)
    assert text.startswith("Google sign-in failed:")
    assert "task-connect google-auth" in text and "GOOGLE_REFRESH_TOKEN" in text
    assert "Testing mode" in text and "7 days" in text


def test_google_wrong_client_is_a_sign_in_error():
    session = FakeSession([FakeResponse(status=401, body={"error": "invalid_client", "error_description": "Unauthorized"})])
    with pytest.raises(SignInError, match="GOOGLE_CLIENT_ID"):
        GoogleTasksClient("c", "s", "r", session=session).task_lists()


def test_google_401_after_fresh_token_is_a_sign_in_error():
    session = FakeSession([
        TOKEN,
        FakeResponse(status=401, body={"error": {"message": "expired"}}),
        FakeResponse(body={"access_token": "at2", "expires_in": 3600}),
        FakeResponse(status=401, body={"error": {"message": "still no"}}),
    ])
    with pytest.raises(SignInError):
        GoogleTasksClient("c", "s", "r", session=session).task_lists()


def test_habitica_401_is_a_sign_in_error():
    session = FakeSession([FakeResponse(status=401, body={"success": False, "message": "There is no account that uses those credentials."})])
    with pytest.raises(SignInError) as e:
        HabiticaClient("u", "t", session=session).todos()
    assert str(e.value) == ("Habitica sign-in failed: There is no account that uses those credentials. "
                            "Check HABITICA_USER_ID and HABITICA_API_TOKEN.")


def test_openproject_401_is_a_sign_in_error():
    session = FakeSession([FakeResponse(status=401, body={"message": "unauthenticated"})])
    with pytest.raises(SignInError, match="OPENPROJECT_API_KEY"):
        OpenProjectClient("https://op.example", "k", session=session).me()


def test_google_api_error_message():
    session = FakeSession([TOKEN, FakeResponse(status=403, body={"error": {"message": "Tasks API has not been used"}})])
    with pytest.raises(ApiError, match="Tasks API has not been used"):
        GoogleTasksClient("c", "s", "r", session=session).task_lists()


# ------------------------------------------------------------------- config
BASE_ENV = {"OPENPROJECT_URL": "https://op.example", "OPENPROJECT_API_KEY": "k"}
ALL_KEYS = [
    "OPENPROJECT_URL", "OPENPROJECT_API_KEY", "HABITICA_USER_ID", "HABITICA_API_TOKEN",
    "GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET", "GOOGLE_REFRESH_TOKEN", "GOOGLE_TASKLIST",
    "OPENPROJECT_PROJECT", "OPENPROJECT_FILTERS", "MAX_REMOVALS", "MAX_REMOVAL_PERCENT",
    "OPENPROJECT_IN_PROGRESS_STATUS",
    "TWO_WAY_DUE_DATES", "SYNC_CHILDREN", "OVERDUE_DIFFICULTY", "TZ",
    "SYNC_COMMENTS",
]


def set_env(monkeypatch, values):
    for k in ALL_KEYS:
        monkeypatch.delenv(k, raising=False)
    for k, v in values.items():
        monkeypatch.setenv(k, v)


def test_config_google_only(monkeypatch):
    set_env(monkeypatch, {**BASE_ENV, "GOOGLE_CLIENT_ID": "c", "GOOGLE_CLIENT_SECRET": "s",
                          "GOOGLE_REFRESH_TOKEN": "r", "GOOGLE_TASKLIST": "Work"})
    cfg = Config.from_env()
    assert cfg.google_enabled and not cfg.habitica_enabled
    assert cfg.google_tasklist == "Work"


def test_config_needs_a_target(monkeypatch):
    set_env(monkeypatch, BASE_ENV)
    with pytest.raises(ConfigError, match="Nothing to sync to"):
        Config.from_env()


def test_config_incomplete_google(monkeypatch):
    set_env(monkeypatch, {**BASE_ENV, "HABITICA_USER_ID": "u", "HABITICA_API_TOKEN": "t",
                          "GOOGLE_CLIENT_ID": "c"})
    with pytest.raises(ConfigError, match="GOOGLE_CLIENT_SECRET, GOOGLE_REFRESH_TOKEN not set"):
        Config.from_env()


def test_config_leave_placeholders_count_as_unset(monkeypatch):
    set_env(monkeypatch, {
        **BASE_ENV, "HABITICA_USER_ID": "u", "HABITICA_API_TOKEN": "t",
        "GOOGLE_CLIENT_ID": "LEAVE_EMPTY", "GOOGLE_CLIENT_SECRET": "LEAVE_EMPTY",
        "GOOGLE_REFRESH_TOKEN": "LEAVE_EMPTY",
        "OPENPROJECT_PROJECT": "LEAVE_EMPTY_WHEN_USING_FILTERS", "OPENPROJECT_FILTERS": "LEAVE_EMPTY",
    })
    cfg = Config.from_env()
    assert not cfg.google_enabled and cfg.habitica_enabled
    assert cfg.openproject_project is None and cfg.openproject_filters is None


def test_config_safety_brake_limits(monkeypatch):
    set_env(monkeypatch, {**BASE_ENV, "HABITICA_USER_ID": "u", "HABITICA_API_TOKEN": "t",
                          "MAX_REMOVALS": "25", "MAX_REMOVAL_PERCENT": "50"})
    cfg = Config.from_env()
    assert (cfg.max_removals, cfg.max_removal_percent) == (25, 50)
    set_env(monkeypatch, {**BASE_ENV, "HABITICA_USER_ID": "u", "HABITICA_API_TOKEN": "t"})
    cfg = Config.from_env()
    assert (cfg.max_removals, cfg.max_removal_percent) == (10, 30)
    set_env(monkeypatch, {**BASE_ENV, "HABITICA_USER_ID": "u", "HABITICA_API_TOKEN": "t",
                          "MAX_REMOVAL_PERCENT": "150"})
    with pytest.raises(ConfigError, match="MAX_REMOVAL_PERCENT"):
        Config.from_env()


def test_openproject_comments_and_lock_version_after_a_status_change():
    session = FakeSession([
        FakeResponse(body={"total": 1, "_embedded": {"elements": [wp_json(9)]}}),
        FakeResponse(body={"id": 9, "lockVersion": 3}),
        FakeResponse(body={"_embedded": {"elements": [
            {"comment": {"raw": "Looks good"}}, {"comment": {"raw": ""}}, {}]}}),
    ])
    op = OpenProjectClient("https://op.example", "k", session=session)
    [w] = op.list_work_packages()
    op.set_status(w, "/api/v3/statuses/7")
    assert (w.status_href, w.lock_version) == ("/api/v3/statuses/7", 3)
    assert op.list_comments(9) == ["Looks good", "", ""]
    assert session.calls[2][1] == "https://op.example/api/v3/work_packages/9/activities"


def test_in_progress_status_setting(monkeypatch):
    base = {"OPENPROJECT_URL": "https://op", "OPENPROJECT_API_KEY": "k",
            "HABITICA_USER_ID": "u", "HABITICA_API_TOKEN": "t"}
    set_env(monkeypatch, base)
    assert Config.from_env().openproject_in_progress_status is None
    set_env(monkeypatch, {**base, "OPENPROJECT_IN_PROGRESS_STATUS": "In progress"})
    assert Config.from_env().openproject_in_progress_status == "In progress"


def test_openproject_set_due_date_sends_lock_version_and_keeps_the_new_one():
    session = FakeSession([
        FakeResponse(body={"total": 1, "_embedded": {"elements": [wp_json(9)]}}),
        FakeResponse(body={"id": 9, "lockVersion": 3, "dueDate": "2027-01-05"}),
        FakeResponse(body={"id": 9, "lockVersion": 4, "dueDate": None}),
    ])
    op = OpenProjectClient("https://op.example", "k", session=session)
    [w] = op.list_work_packages()
    op.set_due_date(w, "2027-01-05")
    method, url, kwargs = session.calls[1]
    assert method == "PATCH" and url.endswith("/work_packages/9")
    assert kwargs["json"] == {"lockVersion": 2, "dueDate": "2027-01-05"}
    assert (w.due_date, w.lock_version) == ("2027-01-05", 3)
    op.set_due_date(w, None)  # clearing sends null, with the new lock version
    assert session.calls[2][2]["json"] == {"lockVersion": 3, "dueDate": None}


def test_two_way_due_dates_setting(monkeypatch):
    base = {"OPENPROJECT_URL": "https://op", "OPENPROJECT_API_KEY": "k",
            "HABITICA_USER_ID": "u", "HABITICA_API_TOKEN": "t"}
    set_env(monkeypatch, base)
    assert Config.from_env().two_way_due_dates is False
    set_env(monkeypatch, {**base, "TWO_WAY_DUE_DATES": "true"})
    assert Config.from_env().two_way_due_dates is True


def test_openproject_children_of_reads_all_statuses_and_the_parent():
    child = wp_json(51)
    child["_links"]["parent"] = {"href": "/api/v3/work_packages/5", "title": "Release"}
    session = FakeSession([FakeResponse(body={"total": 1, "_embedded": {"elements": [child]}})])
    op = OpenProjectClient("https://op.example", "k", session=session)
    [c] = op.children_of([5, 6])
    assert (c.id, c.parent_id) == (51, 5)
    _, url, kwargs = session.calls[0]
    assert url == "https://op.example/api/v3/work_packages"  # any project
    assert json.loads(kwargs["params"]["filters"]) == [
        {"parent": {"operator": "=", "values": ["5", "6"]}},
        {"status": {"operator": "*", "values": []}},
    ]
    assert OpenProjectClient("https://op", "k", session=FakeSession([]))._parse(wp_json(1)).parent_id is None


def test_habitica_checklist_requests():
    ok = FakeResponse(body={"success": True, "data": {"id": "t1"}})
    session = FakeSession([ok, ok, ok, ok])
    hab = HabiticaClient("u", "t", session=session)
    hab.add_checklist_item("t1", "Step [#51]")
    hab.update_checklist_item("t1", "i1", "Step")
    hab.score_checklist_item("t1", "i1")
    hab.delete_checklist_item("t1", "i1")
    base = "https://habitica.com/api/v3/tasks/t1/checklist"
    assert [(m, u, k.get("json")) for m, u, k in session.calls] == [
        ("POST", base, {"text": "Step [#51]"}),
        ("PUT", f"{base}/i1", {"text": "Step"}),
        ("POST", f"{base}/i1/score", None),
        ("DELETE", f"{base}/i1", None),
    ]


def test_google_subtask_is_inserted_with_the_parent_parameter():
    session = FakeSession([TOKEN, FakeResponse(body={"id": "s1"}), FakeResponse(body={"id": "t2"})])
    g = GoogleTasksClient("cid", "csecret", "rtok", session=session)
    g.insert_task("L1", parent="t1", title="Step")
    g.insert_task("L1", title="Top")
    _, url, kwargs = session.calls[1]
    assert url == "https://tasks.googleapis.com/tasks/v1/lists/L1/tasks"
    assert kwargs["params"] == {"parent": "t1"} and kwargs["json"] == {"title": "Step"}
    assert session.calls[2][2]["params"] is None


def test_sync_children_setting(monkeypatch):
    base = {"OPENPROJECT_URL": "https://op", "OPENPROJECT_API_KEY": "k",
            "HABITICA_USER_ID": "u", "HABITICA_API_TOKEN": "t"}
    set_env(monkeypatch, base)
    assert Config.from_env().sync_children is False
    set_env(monkeypatch, {**base, "SYNC_CHILDREN": "true"})
    assert Config.from_env().sync_children is True


@pytest.mark.parametrize("value, expected", [
    ("", None), ("2", ("set", 2.0)), ("1.5", ("set", 1.5)), ("Hard", ("set", 2.0)),
    ("trivial", ("set", 0.1)), ("+1", ("up", 1)), ("+3", ("up", 3)),
])
def test_overdue_difficulty_setting(monkeypatch, value, expected):
    base = {"OPENPROJECT_URL": "https://op", "OPENPROJECT_API_KEY": "k",
            "HABITICA_USER_ID": "u", "HABITICA_API_TOKEN": "t", "OVERDUE_DIFFICULTY": value}
    set_env(monkeypatch, base)
    assert Config.from_env().overdue_difficulty == expected


@pytest.mark.parametrize("value", ["3", "very hard", "+4", "+0", "-1"])
def test_overdue_difficulty_rejects_other_values(monkeypatch, value):
    set_env(monkeypatch, {"OPENPROJECT_URL": "https://op", "OPENPROJECT_API_KEY": "k",
                          "HABITICA_USER_ID": "u", "HABITICA_API_TOKEN": "t", "OVERDUE_DIFFICULTY": value})
    with pytest.raises(ConfigError, match="OVERDUE_DIFFICULTY"):
        Config.from_env()


def test_tz_is_checked_only_when_overdue_is_on(monkeypatch):
    base = {"OPENPROJECT_URL": "https://op", "OPENPROJECT_API_KEY": "k",
            "HABITICA_USER_ID": "u", "HABITICA_API_TOKEN": "t", "TZ": "Mars/Olympus"}
    set_env(monkeypatch, base)
    Config.from_env()  # off: an odd TZ is not our business
    set_env(monkeypatch, {**base, "OVERDUE_DIFFICULTY": "+1"})
    with pytest.raises(ConfigError, match="TZ"):
        Config.from_env()
    set_env(monkeypatch, {**base, "OVERDUE_DIFFICULTY": "+1", "TZ": "Europe/Berlin"})
    assert Config.from_env().timezone == "Europe/Berlin"


def test_openproject_comment_activities_skip_changes_without_a_comment():
    session = FakeSession([FakeResponse(body={"_embedded": {"elements": [
        {"comment": {"raw": ""}, "createdAt": "2026-12-20T10:00:00Z"},
        {"comment": {"raw": " Looks good "}, "createdAt": "2026-12-21T10:00:00Z",
         "_links": {"user": {"href": "/api/v3/users/2", "title": "Jane Doe"}}},
    ]}})])
    op = OpenProjectClient("https://op.example", "k", session=session)
    [c] = op.list_comment_activities(9)
    assert (c.text, c.created_at, c.user_href, c.user_name) == (
        "Looks good", "2026-12-21T10:00:00Z", "/api/v3/users/2", "Jane Doe")
    assert session.calls[0][1] == "https://op.example/api/v3/work_packages/9/activities"
    parsed = OpenProjectClient("https://op", "k", session=FakeSession([]))._parse(
        {**wp_json(1), "updatedAt": "2026-12-22T08:00:00Z"})
    assert parsed.updated_at == "2026-12-22T08:00:00Z"


@pytest.mark.parametrize("value, expected", [("", "off"), ("latest", "latest"), ("COUNT", "count")])
def test_sync_comments_setting(monkeypatch, value, expected):
    set_env(monkeypatch, {"OPENPROJECT_URL": "https://op", "OPENPROJECT_API_KEY": "k",
                          "HABITICA_USER_ID": "u", "HABITICA_API_TOKEN": "t", "SYNC_COMMENTS": value})
    assert Config.from_env().sync_comments == expected


def test_sync_comments_rejects_other_values(monkeypatch):
    set_env(monkeypatch, {"OPENPROJECT_URL": "https://op", "OPENPROJECT_API_KEY": "k",
                          "HABITICA_USER_ID": "u", "HABITICA_API_TOKEN": "t", "SYNC_COMMENTS": "all"})
    with pytest.raises(ConfigError, match="SYNC_COMMENTS"):
        Config.from_env()
