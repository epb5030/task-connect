"""Shared HTTP helpers."""

from __future__ import annotations

import logging
import time

import requests

log = logging.getLogger(__name__)


class ApiError(Exception):
    def __init__(self, service: str, status: int, message: str):
        super().__init__(f"{service} API error {status}: {message}")
        self.service = service
        self.status = status
        self.message = message


class SignInError(ApiError):
    """The app rejected our credentials. Retrying won't help until they are fixed."""

    def __init__(self, service: str, status: int, message: str):
        super().__init__(service, status, message)
        Exception.__init__(self, f"{service} sign-in failed: {message}")


def request_with_retry(
    session: requests.Session,
    method: str,
    url: str,
    *,
    service: str,
    max_retries: int = 5,
    timeout: float = 30,
    **kwargs,
) -> requests.Response:
    """Send a request, waiting and retrying on HTTP 429 and transient 5xx."""
    attempt = 0
    while True:
        resp = session.request(method, url, timeout=timeout, **kwargs)
        if resp.status_code in (429, 502, 503, 504) and attempt < max_retries:
            attempt += 1
            wait = _retry_after(resp) or 2 ** attempt
            log.warning("%s returned %s; retrying in %.0fs", service, resp.status_code, wait)
            time.sleep(wait)
            continue
        return resp


def _retry_after(resp: requests.Response) -> float | None:
    value = resp.headers.get("Retry-After")
    if value:
        try:
            return max(float(value), 1.0)
        except ValueError:
            return None
    return None
