"""One-time Google sign-in that returns a refresh token (loopback flow with PKCE).

Uses an OAuth client of type "Desktop app". Run on your own computer: it opens
your browser, you approve access to Google Tasks, and Google redirects back to a
temporary page on 127.0.0.1 that this command serves.
"""

from __future__ import annotations

import base64
import hashlib
import secrets
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlencode, urlparse

import requests

from .google_tasks import AUTH_URL, SCOPE, TOKEN_URL
from .http import ApiError

TIMEOUT_SECONDS = 300


def run_consent_flow(client_id: str, client_secret: str, open_browser: bool = True) -> str:
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    state = secrets.token_urlsafe(16)
    received: dict[str, str] = {}
    done = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):  # keep the terminal quiet
            pass

        def do_GET(self):
            query = {k: v[0] for k, v in parse_qs(urlparse(self.path).query).items()}
            if "code" not in query and "error" not in query:
                self.send_response(404)
                self.end_headers()
                return
            received.update(query)
            ok = "code" in query and query.get("state") == state
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            message = "Signed in. You can close this tab." if ok else "Sign-in failed. Check the terminal."
            self.wfile.write(f"<html><body><p>{message}</p></body></html>".encode())
            done.set()

    server = HTTPServer(("127.0.0.1", 0), Handler)
    redirect_uri = f"http://127.0.0.1:{server.server_port}"
    url = AUTH_URL + "?" + urlencode(
        {
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": SCOPE,
            "access_type": "offline",
            "prompt": "consent",  # always return a refresh token
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        print("Open this address to sign in to Google (it should open by itself):\n")
        print(url + "\n")
        if open_browser:
            webbrowser.open(url)
        if not done.wait(TIMEOUT_SECONDS):
            raise RuntimeError("timed out waiting for the Google sign-in")
    finally:
        server.shutdown()
        server.server_close()

    if "error" in received:
        raise RuntimeError(f"Google returned: {received['error']}")
    if received.get("state") != state:
        raise RuntimeError("state mismatch; start again")

    resp = requests.post(
        TOKEN_URL,
        data={
            "grant_type": "authorization_code",
            "code": received["code"],
            "client_id": client_id,
            "client_secret": client_secret,
            "redirect_uri": redirect_uri,
            "code_verifier": verifier,
        },
        timeout=30,
    )
    try:
        body = resp.json()
    except ValueError:
        body = {}
    if not resp.ok:
        raise ApiError("Google", resp.status_code, body.get("error_description") or body.get("error") or resp.text)
    if "refresh_token" not in body:
        raise RuntimeError(
            "Google did not return a refresh token. Remove the app's access at "
            "https://myaccount.google.com/permissions and try again."
        )
    return body["refresh_token"]
