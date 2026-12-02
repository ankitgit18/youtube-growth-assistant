"""Competitor & content discovery — runs independently of the commenting workflow.

Searches each channel's niche (topics + campaign keywords) for the most
viewed recent videos, then derives: relevant creators, popular videos,
emerging topics, content gaps versus our own uploads, and video ideas.
Results are stored as an ``insight_reports`` row; discovered videos for
commenting are not touched.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from ..db.models import Channel, InsightReport, Keyword
from ..db.session import Database
from ..youtube.errors import QuotaExceededError, YouTubeError
from .analysis import VideoStat, content_gaps, emerging_topics, popular_videos, top_creators, video_ideas

log = logging.getLogger(__name__)


class ContentInsightsService:
    def __init__(self, db: Database, client_factory):
        self.db = db
        self.client_factory = client_factory

    def analyze(self, channel_slug: str, window_days: int = 90, max_queries: int = 6, per_query: int = 25,
                include_own_uploads: bool = True) -> dict:
        now = datetime.now(timezone.utc)
        with self.db.session() as s:
            ch = s.scalar(select(Channel).where(Channel.slug == channel_slug))
            if ch is None:
                raise ValueError(f"Unknown channel {channel_slug}")
            kws = [k.term for k in s.scalars(select(Keyword).where(Keyword.channel_id == ch.id, Keyword.enabled.is_(True)))]
            queries = list(dict.fromkeys(list(ch.topics or []) + kws))[:max_queries]
            concepts = {t: [t] + list((ch.concepts or {}).get(t, [])) for t in (ch.topics or [])}
            template_set, yt_channel_id, channel_id = ch.template_set or "default", ch.youtube_channel_id, ch.id
            lang = ((ch.audience or {}).get("languages") or [None])[0]
            client = self.client_factory(ch)

        errors: list[str] = []
        stats: dict[str, VideoStat] = {}
        for q in queries:
            try:
                hits = client.search_videos(q, max_results=per_query, published_after=now - timedelta(days=window_days),
                                            relevance_language=lang, order="viewCount")
            except QuotaExceededError as exc:
                errors.append(str(exc))
                break
            except YouTubeError as exc:
                errors.append(f"{q}: {exc}")
                continue
            for h in hits:
                stats.setdefault(h.video_id, VideoStat(h.video_id, h.title, h.channel_id, h.channel_title, h.published_at, query=q))
        if stats:
            try:
                for d in client.get_videos(list(stats)):
                    v = stats[d.video_id]
                    v.views, v.likes, v.comments, v.tags = d.view_count or 0, d.like_count or 0, d.comment_count or 0, d.tags
            except YouTubeError as exc:
                errors.append(f"videos.list: {exc}")

        own_titles: list[str] = []
        if include_own_uploads and yt_channel_id:
            try:
                info = client.get_channels([yt_channel_id])
                if info and info[0].uploads_playlist:
                    ids = client.list_uploads(info[0].uploads_playlist, max_items=100)
                    own_titles = [v.title for v in client.get_videos(ids)]
            except YouTubeError as exc:
                errors.append(f"own uploads: {exc}")

        videos = [v for v in stats.values() if v.channel_id != yt_channel_id]
        gaps = content_gaps(videos, now, concepts, own_titles)
        emerging = emerging_topics(videos, now)
        payload = {
            "generated_at": now.isoformat(), "queries": queries, "window_days": window_days,
            "videos_analyzed": len(videos), "own_uploads_considered": len(own_titles),
            "creators": top_creators(videos, now), "popular_videos": popular_videos(videos, now),
            "emerging_topics": emerging, "content_gaps": gaps,
            "video_ideas": video_ideas(gaps, emerging, template_set), "errors": errors,
        }
        with self.db.session() as s:
            s.add(InsightReport(channel_id=channel_id, window_days=window_days, payload=payload))
        log.info("Insights for %s: %d videos, %d creators, %d gaps", channel_slug, len(videos),
                 len(payload["creators"]), len(gaps))
        return payload

    def latest(self, channel_slug: str) -> InsightReport | None:
        with self.db.session() as s:
            return s.scalar(select(InsightReport).join(Channel, InsightReport.channel_id == Channel.id)
                            .where(Channel.slug == channel_slug).order_by(InsightReport.created_at.desc()).limit(1))
