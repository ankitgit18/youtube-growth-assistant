"""Thin, testable wrapper around the YouTube Data API v3.

Responsibilities: quota budgeting, retry with exponential backoff on rate
limits / transient errors, error classification and response validation.
The underlying ``googleapiclient`` resource is injected so tests can use a
fake service object.
"""
from __future__ import annotations

import logging
import random
import socket
import time
from datetime import datetime, timezone
from typing import Any, Callable

from .errors import (
    InvalidResponseError,
    QuotaExceededError,
    TransientError,
    YouTubeError,
    classify_http_error,
)
from .quota import PURPOSE_DISCOVERY, PURPOSE_PUBLISH, QuotaManager
from .validators import (
    ChannelInfo,
    CommentThreadInfo,
    SearchResult,
    VideoDetails,
    ensure_response,
    parse_items,
)

log = logging.getLogger(__name__)

MAX_COMMENT_LENGTH = 10_000  # YouTube hard limit


def build_youtube_service(credentials=None, api_key: str | None = None):
    """Create a googleapiclient Resource using OAuth credentials or an API key."""
    from googleapiclient.discovery import build

    if credentials is None and not api_key:
        raise YouTubeError("Either OAuth credentials or YOUTUBE_API_KEY is required", code="noCredentials")
    return build("youtube", "v3", credentials=credentials, developerKey=None if credentials else api_key,
                 cache_discovery=False)


class YouTubeClient:
    def __init__(
        self,
        service: Any,
        quota: QuotaManager,
        max_retries: int = 4,
        base_delay: float = 1.0,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self.service = service
        self.quota = quota
        self.max_retries = max_retries
        self.base_delay = base_delay
        self._sleep = sleep

    # ------------------------------------------------------------------ core
    def _execute(self, operation: str, request_factory: Callable[[], Any], purpose: str = PURPOSE_DISCOVERY,
                 retry: bool = True) -> dict:
        """Run one API request. ``retry=False`` is used for writes, where a retry after an
        ambiguous failure could create a duplicate comment."""
        from googleapiclient.errors import HttpError

        self.quota.ensure(operation, purpose)
        max_retries = self.max_retries if retry else 0
        attempt = 0
        while True:
            attempt += 1
            try:
                resp = request_factory().execute(num_retries=0)
                self.quota.record(operation)
                return resp
            except HttpError as exc:
                # A failed request still consumes quota on YouTube's side.
                self.quota.record(operation)
                err = classify_http_error(exc)
                if isinstance(err, QuotaExceededError):
                    self.quota.mark_exhausted()
                    raise err from exc
                if err.retryable and attempt <= max_retries:
                    self._backoff(operation, attempt, err)
                    continue
                raise err from exc
            except (socket.timeout, ConnectionError, TimeoutError, OSError) as exc:
                if attempt <= max_retries:
                    self._backoff(operation, attempt, exc)
                    continue
                raise TransientError(f"{operation}: network error: {exc}", code="network") from exc

    def _backoff(self, operation: str, attempt: int, err: Exception) -> None:
        delay = self.base_delay * (2 ** (attempt - 1)) + random.uniform(0, self.base_delay)
        log.warning("%s failed (%s); retry %d/%d in %.1fs", operation, err, attempt, self.max_retries, delay)
        self._sleep(delay)

    # ------------------------------------------------------------- discovery
    def search_videos(
        self,
        query: str,
        max_results: int = 25,
        published_after: datetime | None = None,
        region_code: str | None = None,
        relevance_language: str | None = None,
        order: str = "relevance",
    ) -> list[SearchResult]:
        results: list[SearchResult] = []
        seen: set[str] = set()
        page_token = None
        while len(results) < max_results:
            params: dict[str, Any] = {
                "part": "snippet",
                "q": query,
                "type": "video",
                "maxResults": min(50, max_results - len(results)),
                "order": order,
                "safeSearch": "moderate",
            }
            if published_after:
                pa = published_after if published_after.tzinfo else published_after.replace(tzinfo=timezone.utc)
                params["publishedAfter"] = pa.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            if region_code:
                params["regionCode"] = region_code
            if relevance_language:
                params["relevanceLanguage"] = relevance_language
            if page_token:
                params["pageToken"] = page_token
            resp = ensure_response(self._execute("search.list", lambda: self.service.search().list(**params)), "search.list")
            for item in parse_items(resp.get("items"), SearchResult):
                if item.video_id not in seen:
                    seen.add(item.video_id)
                    results.append(item)
            page_token = resp.get("nextPageToken")
            if not page_token or not resp.get("items"):
                break
        return results[:max_results]

    def get_videos(self, video_ids: list[str]) -> list[VideoDetails]:
        out: list[VideoDetails] = []
        ids = list(dict.fromkeys(video_ids))
        for i in range(0, len(ids), 50):
            chunk = ids[i:i + 50]
            resp = ensure_response(
                self._execute(
                    "videos.list",
                    lambda: self.service.videos().list(part="snippet,statistics,contentDetails,status", id=",".join(chunk), maxResults=50),
                ),
                "videos.list",
            )
            out.extend(parse_items(resp.get("items"), VideoDetails))
        return out

    def get_channels(self, channel_ids: list[str]) -> list[ChannelInfo]:
        out: list[ChannelInfo] = []
        ids = list(dict.fromkeys(c for c in channel_ids if c))
        for i in range(0, len(ids), 50):
            chunk = ids[i:i + 50]
            resp = ensure_response(
                self._execute("channels.list", lambda: self.service.channels().list(part="snippet,statistics,contentDetails", id=",".join(chunk), maxResults=50)),
                "channels.list",
            )
            out.extend(parse_items(resp.get("items"), ChannelInfo))
        return out

    def get_my_channel(self) -> ChannelInfo:
        resp = ensure_response(
            self._execute("channels.list", lambda: self.service.channels().list(part="snippet,statistics,contentDetails", mine=True)),
            "channels.list",
        )
        items = parse_items(resp.get("items"), ChannelInfo)
        if not items:
            raise InvalidResponseError("The authorized Google account has no YouTube channel", code="noChannel")
        return items[0]

    def list_uploads(self, uploads_playlist_id: str, max_items: int = 50) -> list[str]:
        """Return recent video IDs from a channel's uploads playlist (1 unit per page)."""
        ids: list[str] = []
        page_token = None
        while len(ids) < max_items:
            params = {"part": "contentDetails", "playlistId": uploads_playlist_id, "maxResults": min(50, max_items - len(ids))}
            if page_token:
                params["pageToken"] = page_token
            resp = ensure_response(self._execute("playlistItems.list", lambda: self.service.playlistItems().list(**params)), "playlistItems.list")
            for it in resp.get("items", []):
                vid = ((it or {}).get("contentDetails") or {}).get("videoId")
                if isinstance(vid, str):
                    ids.append(vid)
            page_token = resp.get("nextPageToken")
            if not page_token:
                break
        return ids

    # ------------------------------------------------------------ comments
    def insert_comment(self, video_id: str, text: str) -> CommentThreadInfo:
        text = text.strip()
        if not text:
            raise YouTubeError("Refusing to publish an empty comment", code="emptyComment")
        if len(text) > MAX_COMMENT_LENGTH:
            raise YouTubeError("Comment exceeds YouTube's 10,000 character limit", code="tooLong")
        body = {"snippet": {"videoId": video_id, "topLevelComment": {"snippet": {"textOriginal": text}}}}
        # Never retried automatically: a timeout or 5xx can still have created the comment,
        # so a failed publish is surfaced to the reviewer instead of risking a duplicate.
        resp = self._execute("commentThreads.insert", lambda: self.service.commentThreads().insert(part="snippet", body=body),
                             PURPOSE_PUBLISH, retry=False)
        items = parse_items([resp], CommentThreadInfo)
        if not items:
            raise InvalidResponseError("commentThreads.insert returned an unexpected payload", code="invalidResponse")
        return items[0]

    def get_comment_threads(self, thread_ids: list[str]) -> list[CommentThreadInfo]:
        out: list[CommentThreadInfo] = []
        ids = [t for t in dict.fromkeys(thread_ids) if t]
        for i in range(0, len(ids), 50):
            chunk = ids[i:i + 50]
            resp = ensure_response(
                self._execute("commentThreads.list", lambda: self.service.commentThreads().list(part="snippet", id=",".join(chunk))),
                "commentThreads.list",
            )
            out.extend(parse_items(resp.get("items"), CommentThreadInfo))
        return out
