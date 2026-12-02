"""OAuth sign-in listener: must survive browser pre-connections and stray requests."""
from __future__ import annotations

import json
import re
import socket
import threading
import time
import urllib.request

import pytest
from google_auth_oauthlib.flow import InstalledAppFlow

from ytga.youtube.auth import FileTokenStore, OAuthManager
from ytga.youtube.errors import AuthRequiredError


@pytest.fixture
def mgr(tmp_path, monkeypatch, capsys):
    secrets = tmp_path / "client_secret.json"
    secrets.write_text(json.dumps({"installed": {
        "client_id": "cid.apps.googleusercontent.com", "client_secret": "s",
        "auth_uri": "https://accounts.google.com/o/oauth2/auth", "token_uri": "https://oauth2.googleapis.com/token",
        "redirect_uris": ["http://localhost"]}}))
    captured = {}

    def fake_fetch(self, **kw):
        captured["response"] = kw["authorization_response"]
        self.oauth2session.token = {"access_token": "tok", "refresh_token": "ref", "token_type": "Bearer", "expires_in": 3600,
                                    "expires_at": time.time() + 3600}
        return self.oauth2session.token

    monkeypatch.setattr(InstalledAppFlow, "fetch_token", fake_fetch)
    m = OAuthManager(secrets, FileTokenStore(tmp_path / "tokens"))
    m.captured = captured
    return m


def _redirect_port(capsys_text: str) -> int:
    return int(re.search(r"redirect_uri=http%3A%2F%2Flocalhost%3A(\d+)", capsys_text).group(1))


def test_listener_ignores_preconnect_and_favicon(mgr, capsys):
    result = {}
    t = threading.Thread(target=lambda: result.setdefault("creds", mgr.authorize_interactive("chan", timeout_seconds=30, open_browser=False)))
    t.start()
    for _ in range(50):
        out = capsys.readouterr().out
        if "redirect_uri" in out:
            break
        time.sleep(0.1)
    port = _redirect_port(out)
    # 1) browser pre-connection: open a socket and send nothing
    idle = socket.create_connection(("localhost", port))
    # 2) stray request
    urllib.request.urlopen(f"http://localhost:{port}/favicon.ico", timeout=10).read()
    idle.close()
    # 3) the real redirect from Google
    body = urllib.request.urlopen(f"http://localhost:{port}/?state=x&code=abc&scope=s", timeout=10).read()
    t.join(15)
    assert b"Sign-in complete" in body
    assert result["creds"].token == "tok"
    assert mgr.captured["response"].startswith("https://localhost") and "code=abc" in mgr.captured["response"]
    assert mgr.store.exists("chan")


def test_manual_mode(mgr):
    creds = mgr.authorize_manual("chan", input_fn=lambda _: "http://localhost:8765/?state=x&code=xyz&scope=s")
    assert creds.token == "tok" and mgr.store.exists("chan")


def test_access_denied_explains_test_users(mgr):
    with pytest.raises(AuthRequiredError, match="Test users"):
        mgr.authorize_manual("chan", input_fn=lambda _: "http://localhost:8765/?error=access_denied")


def test_timeout_message_suggests_manual(mgr):
    with pytest.raises(AuthRequiredError, match="--manual"):
        mgr.authorize_interactive("chan", timeout_seconds=1, open_browser=False)
