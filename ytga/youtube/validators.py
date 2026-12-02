"""Validation of external YouTube API responses.

Nothing from the API is trusted blindly: every item is parsed into a
pydantic model; malformed items are logged and skipped rather than written
to the database.
"""
from __future__ import annotations

import logging
import re
from datetime import datetime, timezone
from typing import Any, Iterable, TypeVar

from pydantic import BaseModel, Field, ValidationError, field_validator

log = logging.getLogger(__name__)

VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_\-]{11}$")
CHANNEL_ID_RE = re.compile(r"^UC[A-Za-z0-9_\-]{22}$")
T = TypeVar("T", bound=BaseModel)


def _parse_dt(v: Any) -> datetime | None:
    if v in (None, ""):
        return None
    if isinstance(v, datetime):
        dt = v
    else:
        dt = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def _int_or_none(v: Any) -> int | None:
    try:
        return int(v) if v not in (None, "") else None
    except (TypeError, ValueError):
        return None


class SearchResult(BaseModel):
    video_id: str
    title: str
    description: str = ""
    channel_id: str = ""
    channel_title: str = ""
    published_at: datetime | None = None

    @field_validator("video_id")
    @classmethod
    def _vid(cls, v: str) -> str:
        if not VIDEO_ID_RE.match(v):
            raise ValueError(f"invalid video id {v!r}")
        return v

    @property
    def url(self) -> str:
        return f"https://www.youtube.com/watch?v={self.video_id}"

    @classmethod
    def from_api(cls, item: dict) -> "SearchResult":
        ident = item.get("id") or {}
        if not isinstance(ident, dict) or ident.get("kind") != "youtube#video":
            raise ValueError("search item is not a video")
        sn = item.get("snippet") or {}
        return cls(
            video_id=ident.get("videoId", ""),
            title=_unescape(sn.get("title", "")),
            description=_unescape(sn.get("description", "")),
            channel_id=sn.get("channelId", ""),
            channel_title=_unescape(sn.get("channelTitle", "")),
            published_at=_parse_dt(sn.get("publishedAt")),
        )


class VideoDetails(BaseModel):
    video_id: str
    title: str
    description: str = ""
    channel_id: str = ""
    channel_title: str = ""
    published_at: datetime | None = None
    tags: list[str] = Field(default_factory=list)
    category_id: str | None = None
    default_language: str | None = None
    default_audio_language: str | None = None
    duration: str | None = None
    view_count: int | None = None
    like_count: int | None = None
    comment_count: int | None = None
    comments_enabled: bool = True
    made_for_kids: bool = False

    @field_validator("video_id")
    @classmethod
    def _vid(cls, v: str) -> str:
        if not VIDEO_ID_RE.match(v):
            raise ValueError(f"invalid video id {v!r}")
        return v

    @property
    def url(self) -> str:
        return f"https://www.youtube.com/watch?v={self.video_id}"

    @classmethod
    def from_api(cls, item: dict) -> "VideoDetails":
        if item.get("kind") not in (None, "youtube#video"):
            raise ValueError("not a video resource")
        sn = item.get("snippet") or {}
        st = item.get("statistics") or {}
        cd = item.get("contentDetails") or {}
        status = item.get("status") or {}
        tags = sn.get("tags") or []
        return cls(
            video_id=item.get("id", ""),
            title=sn.get("title", ""),
            description=sn.get("description", ""),
            channel_id=sn.get("channelId", ""),
            channel_title=sn.get("channelTitle", ""),
            published_at=_parse_dt(sn.get("publishedAt")),
            tags=[str(t) for t in tags if isinstance(t, (str, int))][:100],
            category_id=sn.get("categoryId"),
            default_language=sn.get("defaultLanguage"),
            default_audio_language=sn.get("defaultAudioLanguage"),
            duration=cd.get("duration"),
            view_count=_int_or_none(st.get("viewCount")),
            like_count=_int_or_none(st.get("likeCount")),
            comment_count=_int_or_none(st.get("commentCount")),
            # When comments are disabled the API omits commentCount from statistics.
            comments_enabled="commentCount" in st if st else True,
            made_for_kids=bool(status.get("madeForKids", False)),
        )


class ChannelInfo(BaseModel):
    channel_id: str
    title: str
    description: str = ""
    custom_url: str | None = None
    subscriber_count: int | None = None
    video_count: int | None = None
    view_count: int | None = None
    uploads_playlist: str | None = None

    @classmethod
    def from_api(cls, item: dict) -> "ChannelInfo":
        sn = item.get("snippet") or {}
        st = item.get("statistics") or {}
        cd = (item.get("contentDetails") or {}).get("relatedPlaylists") or {}
        cid = item.get("id", "")
        if not CHANNEL_ID_RE.match(cid):
            raise ValueError(f"invalid channel id {cid!r}")
        return cls(
            channel_id=cid,
            title=sn.get("title", ""),
            description=sn.get("description", ""),
            custom_url=sn.get("customUrl"),
            subscriber_count=None if st.get("hiddenSubscriberCount") else _int_or_none(st.get("subscriberCount")),
            video_count=_int_or_none(st.get("videoCount")),
            view_count=_int_or_none(st.get("viewCount")),
            uploads_playlist=cd.get("uploads"),
        )


class CommentThreadInfo(BaseModel):
    thread_id: str
    video_id: str = ""
    text: str = ""
    like_count: int = 0
    reply_count: int = 0
    author_channel_id: str = ""

    @classmethod
    def from_api(cls, item: dict) -> "CommentThreadInfo":
        if not item.get("id"):
            raise ValueError("comment thread without id")
        sn = item.get("snippet") or {}
        top = (sn.get("topLevelComment") or {}).get("snippet") or {}
        return cls(
            thread_id=item["id"],
            video_id=sn.get("videoId", ""),
            text=top.get("textOriginal") or top.get("textDisplay", ""),
            like_count=_int_or_none(top.get("likeCount")) or 0,
            reply_count=_int_or_none(sn.get("totalReplyCount")) or 0,
            author_channel_id=(top.get("authorChannelId") or {}).get("value", ""),
        )


def parse_items(items: Iterable[dict] | None, model: type[T]) -> list[T]:
    out: list[T] = []
    for raw in items or []:
        if not isinstance(raw, dict):
            log.warning("Skipping non-object API item for %s", model.__name__)
            continue
        try:
            out.append(model.from_api(raw))  # type: ignore[attr-defined]
        except (ValidationError, ValueError, TypeError) as exc:
            log.warning("Skipping invalid %s item: %s", model.__name__, exc)
    return out


def ensure_response(resp: Any, kind: str) -> dict:
    """Basic envelope check for list responses."""
    if not isinstance(resp, dict):
        from .errors import InvalidResponseError

        raise InvalidResponseError(f"{kind}: response is not a JSON object", code="invalidResponse")
    items = resp.get("items", [])
    if not isinstance(items, list):
        from .errors import InvalidResponseError

        raise InvalidResponseError(f"{kind}: 'items' is not a list", code="invalidResponse")
    return resp


def _unescape(s: str) -> str:
    # search.list snippets come HTML-escaped
    import html

    return html.unescape(s or "")
