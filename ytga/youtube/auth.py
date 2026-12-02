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

    def authorize_interactive(self, slug: str, port: int = 0):
        """Run the browser-based consent flow and store the token for ``slug``.

        When the Google account manages several channels (brand accounts),
        pick the right channel on Google's consent screen.
        """
        from google_auth_oauthlib.flow import InstalledAppFlow

        if not self.client_secrets.exists():
            raise AuthRequiredError(
                f"OAuth client secrets file not found: {self.client_secrets}. "
                "Download it from Google Cloud Console (see docs/GOOGLE_CLOUD_SETUP.md).",
                code="missingClientSecrets",
            )
        flow = InstalledAppFlow.from_client_secrets_file(str(self.client_secrets), self.scopes)
        creds = flow.run_local_server(port=port, prompt="consent", access_type="offline",
                                      authorization_prompt_message="Opening browser for Google sign-in: {url}")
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
