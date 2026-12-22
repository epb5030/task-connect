"""Minimal Habitica API v3 client."""

from __future__ import annotations

import requests

from .http import ApiError, SignInError, request_with_retry


class HabiticaClient:
    def __init__(
        self,
        user_id: str,
        api_token: str,
        base_url: str = "https://habitica.com",
        session: requests.Session | None = None,
    ):
        self.base_url = base_url.rstrip("/") + "/api/v3"
        self.session = session or requests.Session()
        self.session.headers.update(
            {
                "x-api-user": user_id,
                "x-api-key": api_token,
                # Habitica requires third-party tools to identify themselves.
                "x-client": f"{user_id}-task-connect",
                "Content-Type": "application/json",
            }
        )

    def _request(self, method: str, path: str, **kwargs):
        resp = request_with_retry(
            self.session, method, f"{self.base_url}{path}", service="Habitica", **kwargs
        )
        try:
            body = resp.json()
        except ValueError:
            body = {}
        if resp.status_code == 401:
            raise SignInError(
                "Habitica", 401,
                f"{(body.get('message') or 'rejected').rstrip('.')}. Check HABITICA_USER_ID and HABITICA_API_TOKEN.",
            )
        if not resp.ok or body.get("success") is False:
            raise ApiError("Habitica", resp.status_code, body.get("message") or resp.text)
        return body.get("data")

    def me(self) -> dict:
        return self._request("GET", "/user", params={"userFields": "profile.name,auth.local.username"})

    def todos(self) -> list[dict]:
        return self._request("GET", "/tasks/user", params={"type": "todos"}) or []

    def completed_todos(self) -> list[dict]:
        """The most recently completed To-Dos (Habitica returns the last 30)."""
        return self._request("GET", "/tasks/user", params={"type": "completedTodos"}) or []

    def get_task(self, task_id_or_alias: str) -> dict | None:
        try:
            return self._request("GET", f"/tasks/{task_id_or_alias}")
        except ApiError as e:
            if e.status == 404:
                return None
            raise

    def create_todo(self, **fields) -> dict:
        return self._request("POST", "/tasks/user", json={"type": "todo", **fields})

    def update_task(self, task_id: str, **fields) -> dict:
        return self._request("PUT", f"/tasks/{task_id}", json=fields)

    def score_up(self, task_id: str) -> dict:
        return self._request("POST", f"/tasks/{task_id}/score/up")

    # Checklist items (steps). Each call returns the updated task.
    def add_checklist_item(self, task_id: str, text: str) -> dict:
        return self._request("POST", f"/tasks/{task_id}/checklist", json={"text": text})

    def update_checklist_item(self, task_id: str, item_id: str, text: str) -> dict:
        return self._request("PUT", f"/tasks/{task_id}/checklist/{item_id}", json={"text": text})

    def score_checklist_item(self, task_id: str, item_id: str) -> dict:
        """Toggle the item between ticked and not ticked."""
        return self._request("POST", f"/tasks/{task_id}/checklist/{item_id}/score")

    def delete_checklist_item(self, task_id: str, item_id: str) -> None:
        self._request("DELETE", f"/tasks/{task_id}/checklist/{item_id}")

    def delete_task(self, task_id: str) -> None:
        self._request("DELETE", f"/tasks/{task_id}")
