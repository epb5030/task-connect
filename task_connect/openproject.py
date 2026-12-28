"""Minimal OpenProject API v3 client."""

from __future__ import annotations

import json
from dataclasses import dataclass, field

import requests

from .http import ApiError, SignInError, request_with_retry


@dataclass
class Comment:
    text: str
    created_at: str
    user_href: str | None
    user_name: str


@dataclass
class WorkPackage:
    id: int
    subject: str
    description: str
    due_date: str | None
    priority: str | None
    project: str | None
    status_href: str | None
    status_name: str | None
    lock_version: int
    url: str
    parent_id: int | None = None
    updated_at: str | None = None
    # SYNC_COMMENTS: the comments part of the task notes; filled in by the sync.
    comments_section: str | None = None
    # Child work packages shown as steps (SYNC_CHILDREN); filled in by the sync.
    children: list["WorkPackage"] = field(default_factory=list)


DEFAULT_FILTERS = [
    {"assignee": {"operator": "=", "values": ["me"]}},
    {"status": {"operator": "o", "values": []}},  # "o" = any open status
]


class OpenProjectClient:
    def __init__(self, base_url: str, api_key: str, session: requests.Session | None = None):
        self.base_url = base_url.rstrip("/")
        self.session = session or requests.Session()
        # OpenProject API tokens use basic auth with the literal user name "apikey".
        self.session.auth = ("apikey", api_key)
        self.session.headers.update({"Content-Type": "application/json", "Accept": "application/hal+json"})
        self._statuses: dict[str, dict] | None = None

    # -- low level -----------------------------------------------------
    def _request(self, method: str, path: str, **kwargs) -> dict | None:
        url = path if path.startswith("http") else f"{self.base_url}{path}"
        resp = request_with_retry(self.session, method, url, service="OpenProject", **kwargs)
        if resp.status_code == 401:
            raise SignInError("OpenProject", 401, "the API token was rejected. Check OPENPROJECT_API_KEY.")
        if resp.status_code == 404:
            return None
        if not resp.ok:
            try:
                message = resp.json().get("message", resp.text)
            except ValueError:
                message = resp.text
            raise ApiError("OpenProject", resp.status_code, message)
        return resp.json() if resp.content else {}

    # -- API -----------------------------------------------------------
    def me(self) -> dict:
        data = self._request("GET", "/api/v3/users/me")
        if data is None:
            raise ApiError("OpenProject", 404, "users/me not found")
        return data

    def statuses(self) -> dict[str, dict]:
        """Map of status href -> status resource."""
        if self._statuses is None:
            data = self._request("GET", "/api/v3/statuses") or {}
            items = data.get("_embedded", {}).get("elements", [])
            self._statuses = {s["_links"]["self"]["href"]: s for s in items}
        return self._statuses

    def status_by_name(self, name: str) -> dict | None:
        for status in self.statuses().values():
            if status.get("name", "").lower() == name.lower():
                return status
        return None

    def is_closed(self, wp: WorkPackage) -> bool:
        status = self.statuses().get(wp.status_href or "")
        return bool(status and status.get("isClosed"))

    def list_work_packages(self, filters: list | None = None, project: str | None = None) -> list[WorkPackage]:
        path = f"/api/v3/projects/{project}/work_packages" if project else "/api/v3/work_packages"
        filters = filters if filters is not None else DEFAULT_FILTERS
        page, page_size, results = 1, 100, []
        while True:
            data = self._request(
                "GET",
                path,
                params={"filters": json.dumps(filters), "pageSize": page_size, "offset": page},
            )
            if data is None:
                raise ApiError("OpenProject", 404, f"{path} not found (check OPENPROJECT_PROJECT)")
            elements = data.get("_embedded", {}).get("elements", [])
            results.extend(self._parse(e) for e in elements)
            if not elements or len(results) >= data.get("total", 0):
                return results
            page += 1

    def children_of(self, parent_ids: list[int]) -> list[WorkPackage]:
        """The direct children of these work packages, open and closed, in any project."""
        found: list[WorkPackage] = []
        for i in range(0, len(parent_ids), 50):  # keep the URL short
            ids = [str(p) for p in parent_ids[i:i + 50]]
            found.extend(self.list_work_packages(filters=[
                {"parent": {"operator": "=", "values": ids}},
                {"status": {"operator": "*", "values": []}},  # closed ones too
            ]))
        return found

    def get_work_package(self, wp_id: int) -> WorkPackage | None:
        data = self._request("GET", f"/api/v3/work_packages/{wp_id}")
        return self._parse(data) if data else None

    def set_status(self, wp: WorkPackage, status_href: str) -> None:
        data = self._request(
            "PATCH",
            f"/api/v3/work_packages/{wp.id}",
            json={"lockVersion": wp.lock_version, "_links": {"status": {"href": status_href}}},
        )
        wp.status_href = status_href
        if data and "lockVersion" in data:
            wp.lock_version = int(data["lockVersion"])  # so a later change in this run isn't refused

    def list_comments(self, wp_id: int) -> list[str]:
        """The raw text of the work package's comments, oldest first."""
        data = self._request("GET", f"/api/v3/work_packages/{wp_id}/activities") or {}
        items = data.get("_embedded", {}).get("elements", [])
        return [((a.get("comment") or {}).get("raw") or "") for a in items]

    def list_comment_activities(self, wp_id: int) -> list[Comment]:
        """The work package's comments with author and time, oldest first."""
        data = self._request("GET", f"/api/v3/work_packages/{wp_id}/activities") or {}
        found = []
        for a in data.get("_embedded", {}).get("elements", []):
            text = ((a.get("comment") or {}).get("raw") or "").strip()
            if not text:
                continue  # a change without a comment
            user = (a.get("_links") or {}).get("user") or {}
            found.append(Comment(text=text, created_at=a.get("createdAt") or "",
                                 user_href=user.get("href"), user_name=user.get("title") or "Someone"))
        return found

    def set_due_date(self, wp: WorkPackage, due: str | None) -> None:
        """Set (or, with None, clear) the due date. Updates wp in place on success."""
        data = self._request(
            "PATCH",
            f"/api/v3/work_packages/{wp.id}",
            json={"lockVersion": wp.lock_version, "dueDate": due},
        )
        wp.due_date = due
        if data and "lockVersion" in data:
            wp.lock_version = int(data["lockVersion"])

    def add_comment(self, wp_id: int, text: str) -> None:
        self._request(
            "POST",
            f"/api/v3/work_packages/{wp_id}/activities",
            json={"comment": {"raw": text}},
        )

    # -- helpers -------------------------------------------------------
    def _parse(self, data: dict) -> WorkPackage:
        links = data.get("_links", {})
        return WorkPackage(
            id=int(data["id"]),
            subject=data.get("subject", ""),
            description=(data.get("description") or {}).get("raw") or "",
            due_date=data.get("dueDate"),
            priority=(links.get("priority") or {}).get("title"),
            project=(links.get("project") or {}).get("title"),
            status_href=(links.get("status") or {}).get("href"),
            status_name=(links.get("status") or {}).get("title"),
            lock_version=int(data.get("lockVersion", 0)),
            url=f"{self.base_url}/work_packages/{data['id']}",
            parent_id=_id_from_href((links.get("parent") or {}).get("href")),
            updated_at=data.get("updatedAt"),
        )


def _id_from_href(href: str | None) -> int | None:
    tail = (href or "").rstrip("/").rsplit("/", 1)[-1]
    return int(tail) if tail.isdigit() else None
