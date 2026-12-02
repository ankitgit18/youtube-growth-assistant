"""Google OAuth 2.0 for each managed channel.

* One token per channel slug — authentication is kept separate from channel
  configuration (the DB never stores secrets).
* Tokens live in ``secrets/tokens/<slug>.json`` with owner-only permissions,
  or in the OS keyring (Windows Credential Manager / macOS Keychain) when
  ``YTGA_TOKEN_BACKEND=keyring``.
* Access tokens are refreshed automatically and the refreshed token is saved.
"""
from __future__ import annotations

import json
import logging
import os
import stat
from pathlib import Path
from typing import Protocol

from .errors import AuthRequiredError

log = logging.getLogger(__name__)

SCOPES = ["https://www.googleapis.com/auth/youtube.force-ssl"]


class TokenStore(Protocol):
    def load(self, slug: str) -> str | None: ...
    def save(self, slug: str, token_json: str) -> None: ...
    def delete(self, slug: str) -> None: ...
    def exists(self, slug: str) -> bool: ...


class FileTokenStore:
    def __init__(self, directory: Path):
        self.dir = Path(directory)

    def _path(self, slug: str) -> Path:
        safe = "".join(c for c in slug if c.isalnum() or c in "-_")
        return self.dir / f"{safe}.json"

    def load(self, slug: str) -> str | None:
        p = self._path(slug)
        return p.read_text(encoding="utf-8") if p.exists() else None

    def save(self, slug: str, token_json: str) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.dir, stat.S_IRWXU)
        except OSError:  # pragma: no cover - Windows ACLs differ
            pass
        p = self._path(slug)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(token_json, encoding="utf-8")
        try:
            os.chmod(tmp, stat.S_IRUSR | stat.S_IWUSR)
        except OSError:  # pragma: no cover
            pass
        tmp.replace(p)

    def delete(self, slug: str) -> None:
        p = self._path(slug)
        if p.exists():
            p.unlink()

    def exists(self, slug: str) -> bool:
        return self._path(slug).exists()


class KeyringTokenStore:  # pragma: no cover - depends on OS keyring
    SERVICE = "youtube-growth-assistant"

    def __init__(self):
        import keyring  # optional dependency

        self._kr = keyring

    def load(self, slug: str) -> str | None:
        return self._kr.get_password(self.SERVICE, slug)

    def save(self, slug: str, token_json: str) -> None:
        self._kr.set_password(self.SERVICE, slug, token_json)

    def delete(self, slug: str) -> None:
        try:
            self._kr.delete_password(self.SERVICE, slug)
        except Exception:
            pass

    def exists(self, slug: str) -> bool:
        return self.load(slug) is not None


def make_token_store(backend: str, token_dir: Path) -> TokenStore:
    if backend == "keyring":
        try:
            return KeyringTokenStore()
        except ImportError:
            log.warning("keyring not installed; falling back to file token storage")
    return FileTokenStore(token_dir)


class OAuthManager:
    def __init__(self, client_secrets: Path, store: TokenStore, scopes: list[str] | None = None):
        self.client_secrets = Path(client_secrets)
        self.store = store
        self.scopes = scopes or SCOPES

    def _flow(self):
        from google_auth_oauthlib.flow import InstalledAppFlow

        if not self.client_secrets.exists():
            raise AuthRequiredError(
                f"OAuth client secrets file not found: {self.client_secrets}. "
                "Download it from Google Cloud Console (see docs/GOOGLE_CLOUD_SETUP.md).",
                code="missingClientSecrets",
            )
        return InstalledAppFlow.from_client_secrets_file(str(self.client_secrets), self.scopes)

    def authorize_interactive(self, slug: str, port: int = 0, timeout_seconds: int = 300,
                              open_browser: bool = True):
        """Run the browser-based consent flow and store the token for ``slug``.

        Uses its own localhost listener instead of ``run_local_server``: browsers
        (Chrome/Edge) often open an empty "pre-connection" to localhost, which
        makes the library's single-request listener give up with a timeout.
        This listener ignores such connections and waits for the real redirect.
        When the Google account manages several channels (brand accounts),
        pick the right channel on Google's consent screen.
        """
        import webbrowser

        flow = self._flow()
        server, app = _start_listener(port)
        try:
            flow.redirect_uri = f"http://localhost:{server.server_port}/"
            auth_url, _ = flow.authorization_url(prompt="consent", access_type="offline")
            print("\nOpen this URL in your browser if it does not open automatically:\n" + auth_url + "\n", flush=True)
            if open_browser:
                webbrowser.open(auth_url, new=1, autoraise=True)
            response_uri = _wait_for_redirect(server, app, timeout_seconds)
        finally:
            server.server_close()
        return self._finish(slug, flow, response_uri)

    def authorize_manual(self, slug: str, input_fn=input):
        """Fallback when the localhost redirect cannot reach this program (firewall,
        antivirus, remote desktop). After consent the browser shows "This site can't
        be reached" — copy the full address from the address bar and paste it here."""
        flow = self._flow()
        flow.redirect_uri = "http://localhost:8765/"
        auth_url, _ = flow.authorization_url(prompt="consent", access_type="offline")
        print("\n1. Open this URL in your browser and sign in:\n\n" + auth_url)
        print("\n2. After you click Allow/Continue, the browser shows an error page such as")
        print("   \"This site can't be reached\". That is expected.")
        response_uri = input_fn("3. Copy the FULL address from the address bar and paste it here: ").strip()
        return self._finish(slug, flow, response_uri)

    def _finish(self, slug: str, flow, response_uri: str):
        from urllib.parse import parse_qs, urlparse

        params = parse_qs(urlparse(response_uri).query)
        if "error" in params:
            err = params["error"][0]
            hint = (" Make sure this Google account is listed under Test users on the OAuth consent screen."
                    if err == "access_denied" else "")
            raise AuthRequiredError(f"Google sign-in was not completed: {err}.{hint}", code=err)
        if "code" not in params:
            raise AuthRequiredError("The pasted address does not contain an authorization code "
                                    "(it should contain '?state=...&code=...').", code="noCode")
        # oauthlib insists on https for the response URL; the redirect was to localhost over http.
        flow.fetch_token(authorization_response=response_uri.replace("http://", "https://", 1))
        creds = flow.credentials
        self.store.save(slug, creds.to_json())
        log.info("Stored OAuth token for channel %s", slug)
        return creds

    def load_credentials(self, slug: str):
        """Return valid credentials, refreshing (and persisting) them if needed."""
        from google.auth.exceptions import RefreshError
        from google.auth.transport.requests import Request
        from google.oauth2.credentials import Credentials

        raw = self.store.load(slug)
        if not raw:
            raise AuthRequiredError(
                f"No OAuth token for channel '{slug}'. Run: python -m ytga auth {slug}", code="noToken"
            )
        try:
            creds = Credentials.from_authorized_user_info(json.loads(raw), self.scopes)
        except (ValueError, KeyError) as exc:
            raise AuthRequiredError(f"Stored token for '{slug}' is invalid: {exc}", code="badToken") from exc

        if not creds.valid:
            if creds.expired and creds.refresh_token:
                try:
                    creds.refresh(Request())
                except RefreshError as exc:
                    raise AuthRequiredError(
                        f"Token refresh failed for '{slug}' (revoked or expired). Re-run: python -m ytga auth {slug}",
                        code="refreshFailed",
                    ) from exc
                self.store.save(slug, creds.to_json())
                log.info("Refreshed OAuth token for %s", slug)
            else:
                raise AuthRequiredError(f"Token for '{slug}' is not valid; re-authorize.", code="invalidToken")
        return creds

    def has_token(self, slug: str) -> bool:
        return self.store.exists(slug)

    def revoke_local(self, slug: str) -> None:
        self.store.delete(slug)


# --------------------------------------------------------------------------- #
# Local redirect listener
# --------------------------------------------------------------------------- #
class _RedirectApp:
    def __init__(self):
        self.uri: str | None = None

    def __call__(self, environ, start_response):
        from wsgiref.util import request_uri

        uri = request_uri(environ)
        if "code=" in uri or "error=" in uri:
            self.uri = uri
            body = b"<h2>Sign-in complete.</h2><p>You can close this tab and return to the terminal.</p>"
        else:  # favicon or stray request: keep waiting
            body = b"Waiting for Google sign-in..."
        start_response("200 OK", [("Content-Type", "text/html; charset=utf-8")])
        return [body]


def _start_listener(port: int):
    from wsgiref.simple_server import WSGIRequestHandler, WSGIServer, make_server

    class _QuietHandler(WSGIRequestHandler):
        timeout = 5  # drop idle pre-connections instead of blocking on them

        def log_message(self, *args):  # keep the terminal clean
            pass

    class _TolerantServer(WSGIServer):
        def handle_error(self, request, client_address):  # empty/aborted connections are normal here
            log.debug("Ignored incomplete connection from %s", client_address)

    app = _RedirectApp()
    server = make_server("localhost", port, app, server_class=_TolerantServer, handler_class=_QuietHandler)
    server.timeout = 1
    return server, app


def _wait_for_redirect(server, app: _RedirectApp, timeout_seconds: int) -> str:
    import time

    deadline = time.monotonic() + timeout_seconds
    while app.uri is None:
        if time.monotonic() > deadline:
            raise AuthRequiredError(
                f"No response from Google sign-in within {timeout_seconds}s. Retry, or use: "
                "python -m ytga auth <slug> --manual", code="authTimeout")
        server.handle_request()
    return app.uri
