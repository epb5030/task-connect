import threading
import urllib.request
from urllib.parse import parse_qs, urlencode, urlparse

import pytest

from task_connect import google_auth


class TokenResponse:
    def __init__(self, body, status=200):
        self._body, self.status_code = body, status
        self.text = str(body)

    @property
    def ok(self):
        return self.status_code < 400

    def json(self):
        return self._body


def fake_browser(override=None):
    """Pretends to be the browser: follows Google's redirect back to the local page."""
    def open_url(url):
        q = {k: v[0] for k, v in parse_qs(urlparse(url).query).items()}
        params = {"code": "auth-code", "state": q["state"], **(override or {})}

        def visit():
            # Talk to 127.0.0.1 directly, not through any proxy.
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            opener.open(q["redirect_uri"] + "/?" + urlencode(params)).read()

        threading.Thread(target=visit, daemon=True).start()
        return True
    return open_url


def test_consent_flow_returns_refresh_token(monkeypatch):
    seen = {}

    def post(url, data, timeout):
        seen.update(data)
        return TokenResponse({"access_token": "a", "refresh_token": "the-refresh-token"})

    monkeypatch.setattr(google_auth.webbrowser, "open", fake_browser())
    monkeypatch.setattr(google_auth.requests, "post", post)
    assert google_auth.run_consent_flow("cid", "csecret") == "the-refresh-token"
    assert seen["code"] == "auth-code"
    assert seen["grant_type"] == "authorization_code"
    assert seen["code_verifier"] and seen["redirect_uri"].startswith("http://127.0.0.1:")


def test_consent_flow_rejects_wrong_state(monkeypatch):
    monkeypatch.setattr(google_auth.webbrowser, "open", fake_browser({"state": "forged"}))
    monkeypatch.setattr(google_auth.requests, "post", lambda *a, **k: pytest.fail("must not exchange"))
    with pytest.raises(RuntimeError, match="state mismatch"):
        google_auth.run_consent_flow("cid", "csecret")


def test_consent_flow_user_denied(monkeypatch):
    monkeypatch.setattr(google_auth.webbrowser, "open", fake_browser({"error": "access_denied", "code": ""}))
    with pytest.raises(RuntimeError):
        google_auth.run_consent_flow("cid", "csecret")
