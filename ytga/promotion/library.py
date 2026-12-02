"""Library of your own videos per channel ("My videos").

Videos come from your channel's uploads (synced through the API, ~3 quota
units) or are added one by one by URL. Each has a one-line summary you can
edit; that line is what viewers see next to the link.
"""
from __future__ import annotations

import logging
import re
from datetime import datetime
from urllib.parse import parse_qs, urlparse

from sqlalchemy import func, select

from ..db.models import Channel, CommentDraft, OwnVideo
from ..db.session import Database
from ..youtube.errors import YouTubeError
from ..youtube.validators import VIDEO_ID_RE, VideoDetails

log = logging.getLogger(__name__)

MAX_SUMMARY = 200


def parse_video_id(text: str) -> str:
    """Accept a raw 11-character ID or any common YouTube URL form."""
    t = (text or "").strip()
    if VIDEO_ID_RE.match(t):
        return t
    try:
        u = urlparse(t if "://" in t else f"https://{t}")
    except ValueError:
        u = None
    if u and u.netloc:
        host = u.netloc.lower().removeprefix("www.").removeprefix("m.")
        if host == "youtu.be":
            cand = u.path.strip("/").split("/")[0]
        elif host.endswith("youtube.com"):
            q = parse_qs(u.query)
            if "v" in q:
                cand = q["v"][0]
            else:
                m = re.match(r"^/(?:shorts|embed|live|v)/([^/?#]+)", u.path)
                cand = m.group(1) if m else ""
        else:
            cand = ""
        if VIDEO_ID_RE.match(cand or ""):
            return cand
    raise ValueError(f"Not a YouTube video URL or ID: {text!r}")


def default_summary(d: VideoDetails | OwnVideo) -> str:
    """First sentence of the description (without links/hashtags), else the title."""
    desc = re.sub(r"https?://\S+|#\w+", "", d.description or "")
    desc = " ".join(desc.split())
    first = re.split(r"(?<=[.!?])\s", desc, maxsplit=1)[0] if desc else ""
    text = first if 20 <= len(first) <= MAX_SUMMARY else d.title
    return text[:MAX_SUMMARY].strip()


class OwnVideoService:
    def __init__(self, db: Database, client_factory):
        self.db = db
        self.client_factory = client_factory

    # -------------------------------------------------------------- queries
    def list(self, channel_slug: str, enabled_only: bool = False) -> list[OwnVideo]:
        with self.db.session() as s:
            ch = self._channel(s, channel_slug)
            q = select(OwnVideo).where(OwnVideo.channel_id == ch.id).order_by(OwnVideo.published_at.desc().nullslast())
            if enabled_only:
                q = q.where(OwnVideo.enabled.is_(True))
            return list(s.scalars(q))

    def link_counts(self, channel_slug: str) -> dict[int, int]:
        """How many non-rejected drafts link to each of our videos."""
        with self.db.session() as s:
            ch = self._channel(s, channel_slug)
            rows = s.execute(select(CommentDraft.own_video_id, func.count()).where(
                CommentDraft.channel_id == ch.id, CommentDraft.own_video_id.is_not(None),
                CommentDraft.status != "rejected").group_by(CommentDraft.own_video_id)).all()
            return {vid: n for vid, n in rows}

    # ------------------------------------------------------------ mutations
    def sync_uploads(self, channel_slug: str, max_items: int = 50) -> dict[str, int]:
        """Import recent uploads of this channel. Existing summaries you edited are kept."""
        with self.db.session() as s:
            ch = self._channel(s, channel_slug)
            if not ch.youtube_channel_id:
                raise ValueError(
                    f"'{channel_slug}' has no YouTube channel ID yet. Run `python -m ytga auth {channel_slug}` "
                    "(fills it in automatically) or set youtube_channel_id in channels.yaml.")
            client = self.client_factory(ch)
            yt_id = ch.youtube_channel_id
        info = client.get_channels([yt_id])
        if not info or not info[0].uploads_playlist:
            raise YouTubeError("Could not find the uploads playlist for this channel", code="noUploads")
        ids = client.list_uploads(info[0].uploads_playlist, max_items=max_items)
        details = client.get_videos(ids)
        return self._upsert(channel_slug, details)

    def add(self, channel_slug: str, url_or_id: str, summary: str | None = None) -> OwnVideo:
        vid = parse_video_id(url_or_id)
        with self.db.session() as s:
            ch = self._channel(s, channel_slug)
            client = self.client_factory(ch)
            yt_id = ch.youtube_channel_id
        details = client.get_videos([vid])
        if not details:
            raise ValueError(f"Video {vid} not found (private, deleted or wrong ID)")
        d = details[0]
        if yt_id and d.channel_id and d.channel_id != yt_id:
            raise ValueError(f"Video {vid} belongs to another channel ({d.channel_title}); only add your own videos.")
        self._upsert(channel_slug, [d])
        if summary is not None:
            self.update(channel_slug, vid, summary=summary)
        with self.db.session() as s:
            ch = self._channel(s, channel_slug)
            return s.scalar(select(OwnVideo).where(OwnVideo.channel_id == ch.id, OwnVideo.video_id == vid))

    def update(self, channel_slug: str, video_id: str, summary: str | None = None, enabled: bool | None = None) -> None:
        with self.db.session() as s:
            ch = self._channel(s, channel_slug)
            ov = s.scalar(select(OwnVideo).where(OwnVideo.channel_id == ch.id, OwnVideo.video_id == video_id))
            if ov is None:
                raise ValueError(f"{video_id} is not in the library")
            if summary is not None:
                summary = " ".join(summary.split())
                if re.search(r"https?://|www\.", summary):
                    raise ValueError("Keep links out of the summary; the video link is added automatically.")
                ov.summary = summary[:MAX_SUMMARY]
            if enabled is not None:
                ov.enabled = enabled

    def remove(self, channel_slug: str, video_id: str) -> None:
        with self.db.session() as s:
            ch = self._channel(s, channel_slug)
            ov = s.scalar(select(OwnVideo).where(OwnVideo.channel_id == ch.id, OwnVideo.video_id == video_id))
            if ov is not None:
                s.delete(ov)

    # ------------------------------------------------------------ helpers
    def _upsert(self, channel_slug: str, details: list[VideoDetails]) -> dict[str, int]:
        counts = {"added": 0, "updated": 0}
        with self.db.session() as s:
            ch = self._channel(s, channel_slug)
            for d in details:
                ov = s.scalar(select(OwnVideo).where(OwnVideo.channel_id == ch.id, OwnVideo.video_id == d.video_id))
                if ov is None:
                    ov = OwnVideo(channel_id=ch.id, video_id=d.video_id, title=d.title[:500], url=d.url,
                                  summary=default_summary(d))
                    s.add(ov)
                    counts["added"] += 1
                else:
                    counts["updated"] += 1
                ov.title, ov.description, ov.tags = d.title[:500], d.description or "", d.tags
                ov.published_at, ov.view_count, ov.url = d.published_at, d.view_count, d.url
        log.info("My videos for %s: %s", channel_slug, counts)
        return counts

    @staticmethod
    def _channel(s, slug: str) -> Channel:
        ch = s.scalar(select(Channel).where(Channel.slug == slug))
        if ch is None:
            raise ValueError(f"Unknown channel {slug}")
        return ch
