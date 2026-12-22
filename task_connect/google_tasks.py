"""Minimal Google Tasks API v1 client, authorised with an OAuth refresh token."""

from __future__ import annotations

import time

import requests

from .http import ApiError, SignInError, request_with_retry

TOKEN_URL = "https://oauth2.googleapis.com/token"
AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
API_URL = "https://tasks.googleapis.com/tasks/v1"
SCOPE = "https://www.googleapis.com/auth/tasks"

SIGN_IN_EXPIRED = (
    "the Google sign-in has expired or was revoked. Run `task-connect google-auth` on your "
    "own computer and store the new refresh token as GOOGLE_REFRESH_TOKEN. "
    "If this happens about a week after you signed in, your Google OAuth app is probably still in Testing mode, where Google expires sign-ins after 7 days: publish it (README > Google Tasks setup, step 3), then sign in again."
)


class GoogleTasksClient:
    def __init__(
        self,
        client_id: str,
        client_secret: str,
        refresh_token: str,
        session: requests.Session | None = None,
    ):
        self.client_id = client_id
        self.client_secret = client_secret
        self.refresh_token = refresh_token
        self.session = session or requests.Session()
        self._access_token: str | None = None
        self._expires_at = 0.0

    # -- auth ----------------------------------------------------------
    def _token(self, force: bool = False) -> str:
        if force or not self._access_token or time.time() > self._expires_at - 60:
            resp = request_with_retry(
                self.session,
                "POST",
                TOKEN_URL,
                service="Google",
                data={
                    "grant_type": "refresh_token",
                    "client_id": self.client_id,
                    "client_secret": self.client_secret,
                    "refresh_token": self.refresh_token,
                },
            )
            body = _json(resp)
            if not resp.ok:
                error = body.get("error", "")
                message = body.get("error_description") or error or resp.text
                if error == "invalid_grant":
                    raise SignInError("Google", resp.status_code, SIGN_IN_EXPIRED)
                if error in ("invalid_client", "unauthorized_client"):
                    raise SignInError(
                        "Google", resp.status_code,
                        f"{str(message).rstrip('.')}. Check GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET.",
                    )
                raise ApiError("Google", resp.status_code, message)
            self._access_token = body["access_token"]
            self._expires_at = time.time() + float(body.get("expires_in", 3600))
        return self._access_token

    # -- low level -----------------------------------------------------
    def _request(self, method: str, path: str, **kwargs):
        for attempt in (1, 2):
            resp = request_with_retry(
                self.session,
                method,
                f"{API_URL}{path}",
                service="Google",
                headers={"Authorization": f"Bearer {self._token(force=attempt == 2)}"},
                **kwargs,
            )
            if resp.status_code == 401 and attempt == 1:
                continue  # access token expired early: refresh once and retry
            break
        if resp.status_code == 401:
            raise SignInError("Google", 401, "Google rejected a fresh access token. " + SIGN_IN_EXPIRED)
        if resp.status_code == 404:
            return None
        body = _json(resp)
        if not resp.ok:
            message = (body.get("error") or {}).get("message") if isinstance(body.get("error"), dict) else None
            raise ApiError("Google", resp.status_code, message or resp.text)
        return body

    # -- API -----------------------------------------------------------
    def task_lists(self) -> list[dict]:
        lists, token = [], None
        while True:
            params = {"maxResults": 100, **({"pageToken": token} if token else {})}
            data = self._request("GET", "/users/@me/lists", params=params) or {}
            lists.extend(data.get("items", []))
            token = data.get("nextPageToken")
            if not token:
                return lists

    def find_list(self, title: str) -> dict | None:
        return next((tl for tl in self.task_lists() if tl.get("title") == title), None)

    def create_list(self, title: str) -> dict:
        return self._request("POST", "/users/@me/lists", json={"title": title})

    def tasks(self, list_id: str) -> list[dict]:
        """All tasks in the list, completed and hidden ones included."""
        tasks, token = [], None
        while True:
            params = {
                "maxResults": 100,
                "showCompleted": "true",
                "showHidden": "true",
                **({"pageToken": token} if token else {}),
            }
            data = self._request("GET", f"/lists/{list_id}/tasks", params=params) or {}
            tasks.extend(data.get("items", []))
            token = data.get("nextPageToken")
            if not token:
                return tasks

    def insert_task(self, list_id: str, parent: str | None = None, **fields) -> dict:
        """Create a task; with parent, as a subtask of that task."""
        params = {"parent": parent} if parent else None
        return self._request("POST", f"/lists/{list_id}/tasks", params=params, json=fields)

    def patch_task(self, list_id: str, task_id: str, **fields) -> dict:
        return self._request("PATCH", f"/lists/{list_id}/tasks/{task_id}", json=fields)

    def delete_task(self, list_id: str, task_id: str) -> None:
        self._request("DELETE", f"/lists/{list_id}/tasks/{task_id}")


def _json(resp: requests.Response) -> dict:
    try:
        body = resp.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}
