"""Typed errors for YouTube API failures, plus classification of googleapiclient HttpErrors."""
from __future__ import annotations

import json
from dataclasses import dataclass


class YouTubeError(Exception):
    """Base class. ``code`` is the YouTube error reason (e.g. 'commentsDisabled')."""

    retryable = False

    def __init__(self, message: str, code: str = "unknown", status: int | None = None):
        super().__init__(message)
        self.code = code
        self.status = status


class AuthRequiredError(YouTubeError):
    """No stored credentials, or they can no longer be refreshed. Run `python -m ytga auth <slug>`."""


class ChannelMismatchError(YouTubeError):
    """The OAuth token belongs to a different YouTube channel than the configured one."""


class QuotaExceededError(YouTubeError):
    """Daily quota exhausted (locally budgeted or reported by YouTube)."""


class RateLimitError(YouTubeError):
    retryable = True


class TransientError(YouTubeError):
    retryable = True


class CommentsDisabledError(YouTubeError):
    pass


class ForbiddenError(YouTubeError):
    pass


class NotFoundError(YouTubeError):
    pass


class InvalidResponseError(YouTubeError):
    """The API returned data that failed validation."""


class PublishBlockedError(YouTubeError):
    """Publishing refused by local safety rules (daily cap, spacing, duplicate, status)."""


_QUOTA_REASONS = {"quotaExceeded", "dailyLimitExceeded", "dailyLimitExceededUnreg"}
_RATE_REASONS = {"rateLimitExceeded", "userRateLimitExceeded", "rateLimitExceededUnreg"}


@dataclass
class ParsedHttpError:
    status: int
    reason: str
    message: str


def parse_http_error(exc) -> ParsedHttpError:
    """Extract status / reason / message from a googleapiclient.errors.HttpError."""
    status = int(getattr(getattr(exc, "resp", None), "status", 0) or getattr(exc, "status_code", 0) or 0)
    reason, message = "unknown", str(exc)
    content = getattr(exc, "content", b"") or b""
    try:
        data = json.loads(content.decode("utf-8") if isinstance(content, (bytes, bytearray)) else content)
        err = data.get("error", {})
        message = err.get("message", message)
        errs = err.get("errors") or []
        if errs:
            reason = errs[0].get("reason", reason)
        elif err.get("status"):
            reason = err["status"]
    except (ValueError, AttributeError, TypeError):
        pass
    return ParsedHttpError(status=status, reason=reason, message=message)


def classify_http_error(exc) -> YouTubeError:
    p = parse_http_error(exc)
    if p.reason in _QUOTA_REASONS:
        return QuotaExceededError(p.message, p.reason, p.status)
    if p.reason in _RATE_REASONS or p.status == 429:
        return RateLimitError(p.message, p.reason, p.status)
    if p.status >= 500:
        return TransientError(p.message, p.reason, p.status)
    if p.reason == "commentsDisabled":
        return CommentsDisabledError(p.message, p.reason, p.status)
    if p.status == 401:
        return AuthRequiredError(p.message, p.reason, p.status)
    if p.status == 403:
        return ForbiddenError(p.message, p.reason, p.status)
    if p.status == 404:
        return NotFoundError(p.message, p.reason, p.status)
    return YouTubeError(p.message, p.reason, p.status)
