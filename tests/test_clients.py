"""Checks that the API clients send the requests the two APIs expect."""

from __future__ import annotations

import json
from urllib.parse import parse_qs, urlparse

import pytest
import requests

from task_connect.config import Config, ConfigError
from task_connect.habitica import HabiticaClient
from task_connect.http import ApiError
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
