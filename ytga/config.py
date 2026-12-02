"""Application settings loaded from environment variables / a local .env file.

Secrets (API keys, OAuth client secrets, tokens) are never read from the
channel configuration or the database — only from the environment or from
files inside the git-ignored ``secrets/`` directory.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _bool(value: str | None, default: bool = False) -> bool:
    if value is None or value == "":
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _int(value: str | None, default: int) -> int:
    try:
        return int(value) if value not in (None, "") else default
    except ValueError:
        return default


def _float(value: str | None, default: float) -> float:
    try:
        return float(value) if value not in (None, "") else default
    except ValueError:
        return default


def _path(value: str | None, default: str) -> Path:
    p = Path(value or default)
    return p if p.is_absolute() else PROJECT_ROOT / p


@dataclass(frozen=True)
class Settings:
    youtube_api_key: str | None
    oauth_client_secrets: Path
    token_dir: Path
    token_backend: str
    database_url: str
    log_dir: Path
    log_level: str
    daily_quota: int
    quota_reserve_for_publishing: int
    max_comments_per_channel_per_day: int
    min_seconds_between_comments: int
    max_link_share: float
    max_links_per_own_video_per_week: int
    llm_enabled: bool
    llm_model: str
    llm_fallbacks: bool
    channels_file: Path
    templates_file: Path
    scopes: tuple[str, ...] = field(
        default=("https://www.googleapis.com/auth/youtube.force-ssl",)
    )

    @property
    def anthropic_key_present(self) -> bool:
        return bool(os.getenv("ANTHROPIC_API_KEY") or os.getenv("ANTHROPIC_AUTH_TOKEN"))


def _resolve_db_url(raw: str) -> str:
    """Make relative sqlite paths relative to the project root and ensure the folder exists."""
    prefix = "sqlite:///"
    if raw.startswith(prefix) and not raw.startswith("sqlite:////") and ":memory:" not in raw:
        rel = raw[len(prefix):]
        p = Path(rel)
        if not p.is_absolute():
            p = PROJECT_ROOT / p
        p.parent.mkdir(parents=True, exist_ok=True)
        return f"{prefix}{p.as_posix()}"
    return raw


def load_settings(env_file: str | Path | None = None) -> Settings:
    load_dotenv(env_file or PROJECT_ROOT / ".env", override=False)
    return Settings(
        youtube_api_key=os.getenv("YOUTUBE_API_KEY") or None,
        oauth_client_secrets=_path(os.getenv("GOOGLE_OAUTH_CLIENT_SECRETS"), "secrets/client_secret.json"),
        token_dir=_path(os.getenv("YTGA_TOKEN_DIR"), "secrets/tokens"),
        token_backend=(os.getenv("YTGA_TOKEN_BACKEND") or "file").lower(),
        database_url=_resolve_db_url(os.getenv("YTGA_DATABASE_URL") or "sqlite:///data/ytga.db"),
        log_dir=_path(os.getenv("YTGA_LOG_DIR"), "logs"),
        log_level=(os.getenv("YTGA_LOG_LEVEL") or "INFO").upper(),
        daily_quota=_int(os.getenv("YTGA_DAILY_QUOTA"), 10_000),
        quota_reserve_for_publishing=_int(os.getenv("YTGA_QUOTA_RESERVE_FOR_PUBLISHING"), 1_000),
        max_comments_per_channel_per_day=_int(os.getenv("YTGA_MAX_COMMENTS_PER_CHANNEL_PER_DAY"), 10),
        min_seconds_between_comments=_int(os.getenv("YTGA_MIN_SECONDS_BETWEEN_COMMENTS"), 180),
        max_link_share=_float(os.getenv("YTGA_MAX_LINK_SHARE"), 0.2),
        max_links_per_own_video_per_week=_int(os.getenv("YTGA_MAX_LINKS_PER_OWN_VIDEO_PER_WEEK"), 3),
        llm_enabled=_bool(os.getenv("YTGA_LLM_ENABLED")),
        llm_model=os.getenv("YTGA_LLM_MODEL") or "claude-opus-5-5",
        llm_fallbacks=_bool(os.getenv("YTGA_LLM_FALLBACKS"), True),
        channels_file=_path(os.getenv("YTGA_CHANNELS_FILE"), "config/channels.yaml"),
        templates_file=_path(os.getenv("YTGA_TEMPLATES_FILE"), "config/comment_templates.yaml"),
    )


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return load_settings()
