"""Publishing of human-approved comments — one at a time, with safety limits.

Guards (all enforced here, not just in the UI):
* only drafts in status ``approved`` can be published
* the final text is re-checked against the content policy
* at most one comment per (our channel, YouTube video) — DB unique constraint
* per-channel daily cap and minimum spacing between comments
* the OAuth token must belong to the configured YouTube channel
* the target video must still exist and accept comments
* there is no bulk or unattended mode: every call publishes one draft
"""
from __future__ import annotations

import logging
import math
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select

from ..comments.safety import check_comment
from ..db.models import Channel, CommentDraft, DiscoveredVideo, EngagementMetric, PublishedComment, utcnow
from ..db.session import Database
from ..youtube.client import YouTubeClient
from ..youtube.errors import PublishBlockedError, YouTubeError

log = logging.getLogger(__name__)


def compose_text(d: CommentDraft, allow_links: bool) -> str:
    """Comment body, plus (when allowed) the optional note and link on their own lines."""
    text = d.final_text
    if d.resource_url and allow_links:
        note = (d.resource_note or "").strip()
        text += f"\n\n{note}\n{d.resource_url}" if note else f"\n\n{d.resource_url}"
    return text


@dataclass
class PublishOutcome:
    draft_id: int
    ok: bool
    status: str
    thread_id: str | None = None
    error_code: str | None = None
    error_message: str | None = None


class Publisher:
    def __init__(self, db: Database, client_factory, max_per_day: int = 10, min_interval_seconds: int = 180,
                 verify_identity=None, max_link_share: float | None = 0.2):
        """``client_factory(channel) -> YouTubeClient`` must return an OAuth client acting as that channel.
        ``verify_identity(channel, client) -> youtube_channel_id`` checks the token belongs to the channel."""
        self.db = db
        self.client_factory = client_factory
        self.max_per_day = max_per_day
        self.min_interval = min_interval_seconds
        self.verify_identity = verify_identity
        self.max_link_share = max_link_share

    # ------------------------------------------------------------ checks
    def preflight(self, draft_id: int) -> list[str]:
        """Reasons a draft cannot be published right now (empty list = OK)."""
        with self.db.session() as s:
            return self._preflight(s, draft_id)

    def _preflight(self, s, draft_id: int) -> list[str]:
        d = s.get(CommentDraft, draft_id)
        if d is None:
            return ["draft not found"]
        problems: list[str] = []
        if d.status != "approved":
            problems.append(f"draft status is '{d.status}', must be 'approved'")
        v = s.get(DiscoveredVideo, d.discovered_video_id)
        ch = s.get(Channel, d.channel_id)
        if not ch.enabled:
            problems.append("channel is disabled")
        if not v.comments_enabled or v.made_for_kids:
            problems.append("video does not accept comments")
        problems += check_comment(d.final_text, f"{v.title}\n{v.description}").problems
        existing = s.scalar(select(PublishedComment).where(PublishedComment.channel_id == ch.id,
                                                           PublishedComment.youtube_video_id == v.video_id))
        if existing is not None and existing.status == "published":
            problems.append("this channel has already commented on this video")
        since = utcnow() - timedelta(days=1)
        today = s.scalar(select(func.count(PublishedComment.id)).where(
            PublishedComment.channel_id == ch.id, PublishedComment.status == "published",
            PublishedComment.published_at >= since)) or 0
        if today >= self.max_per_day:
            problems.append(f"daily limit reached ({self.max_per_day} comments per 24h for this channel)")
        last = s.scalar(select(func.max(PublishedComment.published_at)).where(
            PublishedComment.channel_id == ch.id, PublishedComment.status == "published"))
        if last is not None and self.min_interval and (utcnow() - last).total_seconds() < self.min_interval:
            wait = int(self.min_interval - (utcnow() - last).total_seconds())
            problems.append(f"please wait {wait}s before the next comment from this channel")
        if d.resource_url and not ch.allow_links:
            problems.append("draft has a resource URL but links are disabled for this channel")
        if d.resource_url and self.max_link_share is not None:
            week = utcnow() - timedelta(days=7)
            pub_7d = s.scalar(select(func.count(PublishedComment.id)).where(
                PublishedComment.channel_id == ch.id, PublishedComment.status == "published",
                PublishedComment.published_at >= week)) or 0
            links_7d = s.scalar(select(func.count(PublishedComment.id)).join(
                CommentDraft, PublishedComment.draft_id == CommentDraft.id).where(
                PublishedComment.channel_id == ch.id, PublishedComment.status == "published",
                PublishedComment.published_at >= week, CommentDraft.resource_url.is_not(None))) or 0
            allowed = max(1, math.floor(self.max_link_share * (pub_7d + 1)))
            if links_7d >= allowed:
                problems.append(f"link limit reached ({links_7d} of the last {pub_7d} published comments had links; "
                                f"max {int(self.max_link_share * 100)}%) — remove the link or post comments without links first")
        return problems

    # ----------------------------------------------------------- publish
    def publish(self, draft_id: int) -> PublishOutcome:
        with self.db.session() as s:
            problems = self._preflight(s, draft_id)
            if problems:
                raise PublishBlockedError("; ".join(problems), code="blocked")
            d = s.get(CommentDraft, draft_id)
            v = s.get(DiscoveredVideo, d.discovered_video_id)
            ch = s.get(Channel, d.channel_id)
            text = compose_text(d, ch.allow_links)
            row = s.scalar(select(PublishedComment).where(PublishedComment.draft_id == d.id))
            if row is None:
                row = PublishedComment(draft_id=d.id, channel_id=ch.id, campaign_id=d.campaign_id, youtube_video_id=v.video_id)
                s.add(row)
            row.attempts = (row.attempts or 0) + 1
            row.last_attempt_at = utcnow()
            row.text_published = text
            s.flush()
            row_id, video_id = row.id, v.video_id

        try:
            with self.db.session() as s:
                ch = s.get(Channel, self._channel_id(draft_id))
                client: YouTubeClient = self.client_factory(ch)
                if self.verify_identity is not None:
                    yt_id = self.verify_identity(ch, client)
                    if not ch.youtube_channel_id:
                        ch.youtube_channel_id = yt_id
            details = client.get_videos([video_id])
            if not details:
                raise YouTubeError("Video is no longer available", code="videoNotFound")
            if not details[0].comments_enabled:
                raise YouTubeError("Comments are disabled on this video", code="commentsDisabled")
            thread = client.insert_comment(video_id, text)
        except YouTubeError as exc:
            return self._record_failure(draft_id, row_id, exc.code, str(exc))
        except Exception as exc:  # unexpected — record and surface, never crash the dashboard
            log.exception("Unexpected publish error")
            return self._record_failure(draft_id, row_id, "unexpected", str(exc))

        with self.db.session() as s:
            row = s.get(PublishedComment, row_id)
            row.status, row.comment_thread_id = "published", thread.thread_id
            row.published_at, row.error_code, row.error_message = utcnow(), None, None
            d = s.get(CommentDraft, draft_id)
            d.status = "published"
        log.info("Published draft %s as thread %s on %s", draft_id, thread.thread_id, video_id)
        return PublishOutcome(draft_id, True, "published", thread_id=thread.thread_id)

    def _channel_id(self, draft_id: int) -> int:
        with self.db.session() as s:
            return s.get(CommentDraft, draft_id).channel_id

    def _record_failure(self, draft_id: int, row_id: int, code: str, message: str) -> PublishOutcome:
        with self.db.session() as s:
            row = s.get(PublishedComment, row_id)
            row.status, row.error_code, row.error_message = "failed", code, message[:2000]
            s.get(CommentDraft, draft_id).status = "failed"
        log.error("Publish failed for draft %s: %s %s", draft_id, code, message)
        return PublishOutcome(draft_id, False, "failed", error_code=code, error_message=message)

    # ------------------------------------------------------------ metrics
    def refresh_metrics(self, channel_slug: str) -> int:
        """Snapshot like / reply counts of this channel's published comments (1 unit per 50)."""
        with self.db.session() as s:
            ch = s.scalar(select(Channel).where(Channel.slug == channel_slug))
            if ch is None:
                raise ValueError(f"Unknown channel {channel_slug}")
            rows = list(s.scalars(select(PublishedComment).where(
                PublishedComment.channel_id == ch.id, PublishedComment.status == "published",
                PublishedComment.comment_thread_id.is_not(None))))
            if not rows:
                return 0
            client = self.client_factory(ch)
            by_thread = {r.comment_thread_id: r for r in rows}
        threads = {t.thread_id: t for t in client.get_comment_threads(list(by_thread))}
        today = datetime.now(timezone.utc).date()
        with self.db.session() as s:
            for tid, r in by_thread.items():
                m = s.scalar(select(EngagementMetric).where(EngagementMetric.published_comment_id == r.id,
                                                            EngagementMetric.captured_on == today))
                if m is None:
                    m = EngagementMetric(published_comment_id=r.id, channel_id=r.channel_id, captured_on=today)
                    s.add(m)
                t = threads.get(tid)
                m.like_count = t.like_count if t else 0
                m.reply_count = t.reply_count if t else 0
                m.still_visible = t is not None   # missing = removed, held for review, or spam-filtered
                m.captured_at = utcnow()
        return len(by_thread)
