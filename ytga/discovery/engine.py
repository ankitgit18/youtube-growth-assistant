"""Keyword-based video discovery.

For each enabled campaign of a channel, every enabled keyword is searched
(search.list, 100 units/page), new video IDs are enriched with videos.list
(1 unit per 50 videos) and stored in ``discovered_videos``. Duplicates are
filtered in memory, at the database level (unique constraint) and by
near-duplicate title fingerprint.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Callable

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from ..db.models import Campaign, Channel, DiscoveredVideo, DiscoveryRun, Keyword, utcnow
from ..db.session import Database
from ..youtube.client import YouTubeClient
from ..youtube.errors import QuotaExceededError, YouTubeError
from ..youtube.validators import VideoDetails
from .dedupe import title_fingerprint

log = logging.getLogger(__name__)


@dataclass
class DiscoveryResult:
    channel_slug: str
    keywords_searched: int = 0
    videos_found: int = 0
    videos_new: int = 0
    duplicates_flagged: int = 0
    quota_used: int = 0
    errors: list[str] = field(default_factory=list)
    status: str = "success"
    new_video_ids: list[int] = field(default_factory=list)


class DiscoveryEngine:
    def __init__(self, db: Database, client_factory: Callable[[Channel], YouTubeClient]):
        self.db = db
        self.client_factory = client_factory

    # ------------------------------------------------------------------ API
    def run_channel(self, channel_slug: str, campaign_id: int | None = None,
                    max_keywords: int | None = None) -> DiscoveryResult:
        with self.db.session() as s:
            channel = s.scalar(select(Channel).where(Channel.slug == channel_slug))
            if channel is None:
                raise ValueError(f"Unknown channel {channel_slug}")
            if not channel.enabled:
                log.info("Channel %s disabled; skipping discovery", channel_slug)
                return DiscoveryResult(channel_slug, status="skipped")
            q = select(Campaign).where(Campaign.channel_id == channel.id, Campaign.enabled.is_(True))
            if campaign_id:
                q = q.where(Campaign.id == campaign_id)
            plan = []
            for camp in s.scalars(q):
                kws = [k for k in camp.keywords if k.enabled]
                # least-recently searched first so quota is spread fairly across keywords
                kws.sort(key=lambda k: k.last_searched_at or datetime.min)
                for k in kws:
                    plan.append((camp.id, k.id, k.term, camp.search_limit, camp.max_age_days,
                                 camp.region_code, camp.relevance_language, camp.search_order))
            channel_id = channel.id
        if max_keywords:
            plan = plan[:max_keywords]
        return self._run(channel_slug, channel_id, plan, campaign_id)

    def search_keyword(self, channel_slug: str, campaign_id: int, term: str, limit: int | None = None) -> DiscoveryResult:
        """Ad-hoc search from the dashboard; the keyword is saved to the campaign."""
        term = " ".join(term.split())
        if not term:
            raise ValueError("Keyword must not be empty")
        with self.db.session() as s:
            camp = s.get(Campaign, campaign_id)
            channel = s.scalar(select(Channel).where(Channel.slug == channel_slug))
            if camp is None or channel is None or camp.channel_id != channel.id:
                raise ValueError("Campaign does not belong to channel")
            kw = s.scalar(select(Keyword).where(Keyword.campaign_id == camp.id, Keyword.term.ilike(term)))
            if kw is None:
                kw = Keyword(campaign_id=camp.id, channel_id=channel.id, term=term)
                s.add(kw)
                s.flush()
            plan = [(camp.id, kw.id, kw.term, limit or camp.search_limit, camp.max_age_days,
                     camp.region_code, camp.relevance_language, camp.search_order)]
            channel_id = channel.id
        return self._run(channel_slug, channel_id, plan, campaign_id)

    # ------------------------------------------------------------ internals
    def _run(self, slug: str, channel_id: int, plan: list[tuple], campaign_id: int | None) -> DiscoveryResult:
        result = DiscoveryResult(slug)
        with self.db.session() as s:
            run = DiscoveryRun(channel_id=channel_id, campaign_id=campaign_id)
            s.add(run)
            s.flush()
            run_id = run.id
            channel = s.get(Channel, channel_id)
            client = self.client_factory(channel)
        used_before = client.quota.used_today()

        try:
            for camp_id, kw_id, term, limit, max_age, region, lang, order in plan:
                try:
                    self._search_one(client, channel_id, camp_id, kw_id, term, limit, max_age, region, lang, order, result)
                except QuotaExceededError as exc:
                    result.errors.append(str(exc))
                    result.status = "partial" if result.keywords_searched else "failed"
                    log.warning("Quota exhausted during discovery for %s: %s", slug, exc)
                    break
                except YouTubeError as exc:
                    result.errors.append(f"{term}: {exc.code}: {exc}")
                    result.status = "partial"
                    log.error("Discovery error for keyword %r: %s", term, exc)
        finally:
            result.quota_used = max(0, client.quota.used_today() - used_before)
            with self.db.session() as s:
                run = s.get(DiscoveryRun, run_id)
                run.finished_at = utcnow()
                run.keywords_searched = result.keywords_searched
                run.videos_found = result.videos_found
                run.videos_new = result.videos_new
                run.quota_used = result.quota_used
                run.status = result.status
                run.error = "\n".join(result.errors)[:4000] or None
        log.info("Discovery %s: %d keywords, %d found, %d new, %d quota units",
                 slug, result.keywords_searched, result.videos_found, result.videos_new, result.quota_used)
        return result

    def _search_one(self, client: YouTubeClient, channel_id: int, camp_id: int, kw_id: int, term: str, limit: int,
                    max_age: int, region: str | None, lang: str | None, order: str, result: DiscoveryResult) -> None:
        published_after = datetime.now(timezone.utc) - timedelta(days=max_age)
        hits = client.search_videos(term, max_results=limit, published_after=published_after,
                                    region_code=region, relevance_language=lang, order=order)
        result.keywords_searched += 1
        result.videos_found += len(hits)

        with self.db.session() as s:
            kw = s.get(Keyword, kw_id)
            if kw:
                kw.last_searched_at = utcnow()
            existing = set(s.scalars(select(DiscoveredVideo.video_id).where(
                DiscoveredVideo.channel_id == channel_id,
                DiscoveredVideo.video_id.in_([h.video_id for h in hits]))))
        new_ids = [h.video_id for h in hits if h.video_id not in existing]
        if not new_ids:
            return
        details = {d.video_id: d for d in client.get_videos(new_ids)}
        by_id = {h.video_id: h for h in hits}

        for vid in new_ids:
            d = details.get(vid)
            if d is None:  # removed/private between search and details — fall back to snippet only
                h = by_id[vid]
                d = VideoDetails(video_id=h.video_id, title=h.title, description=h.description,
                                 channel_id=h.channel_id, channel_title=h.channel_title, published_at=h.published_at)
            self._store(channel_id, camp_id, kw_id, d, result)

    def _store(self, channel_id: int, camp_id: int, kw_id: int, d: VideoDetails, result: DiscoveryResult) -> None:
        fp = title_fingerprint(d.title)
        with self.db.session() as s:
            dup = None
            if fp:
                dup = s.scalar(select(DiscoveredVideo).where(
                    DiscoveredVideo.channel_id == channel_id,
                    DiscoveredVideo.title_fingerprint == fp,
                    DiscoveredVideo.duplicate_of_id.is_(None)).limit(1))
            row = DiscoveredVideo(
                channel_id=channel_id, campaign_id=camp_id, keyword_id=kw_id,
                video_id=d.video_id, title=d.title[:500], description=d.description or "",
                yt_channel_title=d.channel_title, yt_channel_id=d.channel_id,
                published_at=d.published_at, url=d.url, tags=d.tags, category_id=d.category_id,
                default_language=d.default_language, default_audio_language=d.default_audio_language,
                duration=d.duration, view_count=d.view_count, like_count=d.like_count,
                comment_count=d.comment_count, comments_enabled=d.comments_enabled,
                made_for_kids=d.made_for_kids, title_fingerprint=fp,
            )
            if dup is not None:
                row.duplicate_of_id = dup.id
                row.status = "duplicate"
            s.add(row)
            try:
                s.flush()
            except IntegrityError:
                s.rollback()
                return  # raced with another run; unique constraint did its job
            result.videos_new += 1
            result.new_video_ids.append(row.id)
            if dup is not None:
                result.duplicates_flagged += 1
