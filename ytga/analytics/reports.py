"""Analytics queries for the dashboard (pandas DataFrames)."""
from __future__ import annotations

import pandas as pd
from sqlalchemy import case, func, select

from ..db.models import (
    Campaign,
    Channel,
    CommentDraft,
    DiscoveredVideo,
    DiscoveryRun,
    EngagementMetric,
    Keyword,
    PublishedComment,
    RelevanceScore,
)
from ..db.session import Database
from ..relevance.engine import HIGH, REVIEW


def overview(db: Database, channel_id: int | None = None) -> dict[str, int]:
    def f(q, model):
        return q.where(model.channel_id == channel_id) if channel_id else q

    with db.session() as s:
        return {
            "channels": s.scalar(select(func.count(Channel.id))) or 0,
            "channels_enabled": s.scalar(select(func.count(Channel.id)).where(Channel.enabled.is_(True))) or 0,
            "videos_discovered": s.scalar(f(select(func.count(DiscoveredVideo.id)), DiscoveredVideo)) or 0,
            "relevant_videos": s.scalar(f(select(func.count(RelevanceScore.id)).where(
                RelevanceScore.classification.in_([HIGH, REVIEW])), RelevanceScore)) or 0,
            "highly_relevant": s.scalar(f(select(func.count(RelevanceScore.id)).where(
                RelevanceScore.classification == HIGH), RelevanceScore)) or 0,
            "pending_reviews": s.scalar(f(select(func.count(CommentDraft.id)).where(
                CommentDraft.status == "pending_review"), CommentDraft)) or 0,
            "approved": s.scalar(f(select(func.count(CommentDraft.id)).where(CommentDraft.status == "approved"), CommentDraft)) or 0,
            "published_comments": s.scalar(f(select(func.count(PublishedComment.id)).where(
                PublishedComment.status == "published"), PublishedComment)) or 0,
            "failed_publications": s.scalar(f(select(func.count(PublishedComment.id)).where(
                PublishedComment.status == "failed"), PublishedComment)) or 0,
        }


def discovery_stats(db: Database) -> pd.DataFrame:
    with db.session() as s:
        rows = s.execute(
            select(Channel.name.label("channel"), Campaign.name.label("campaign"),
                   func.count(DiscoveryRun.id).label("runs"),
                   func.coalesce(func.sum(DiscoveryRun.videos_found), 0).label("videos_found"),
                   func.coalesce(func.sum(DiscoveryRun.videos_new), 0).label("videos_new"),
                   func.coalesce(func.sum(DiscoveryRun.quota_used), 0).label("quota_units"),
                   func.max(DiscoveryRun.finished_at).label("last_run"))
            .join(Channel, DiscoveryRun.channel_id == Channel.id)
            .outerjoin(Campaign, DiscoveryRun.campaign_id == Campaign.id)
            .group_by(Channel.name, Campaign.name)).all()
    return pd.DataFrame(rows, columns=["channel", "campaign", "runs", "videos_found", "videos_new", "quota_units", "last_run"]) \
        .fillna({"campaign": "(all campaigns)"})


def discoveries_per_day(db: Database) -> pd.DataFrame:
    with db.session() as s:
        rows = s.execute(select(Channel.name, DiscoveredVideo.discovered_at)
                         .join(Channel, DiscoveredVideo.channel_id == Channel.id)).all()
    df = pd.DataFrame(rows, columns=["channel", "discovered_at"])
    if df.empty:
        return df
    df["day"] = pd.to_datetime(df["discovered_at"]).dt.date
    return df.groupby(["day", "channel"]).size().unstack(fill_value=0)


def relevance_distribution(db: Database) -> pd.DataFrame:
    with db.session() as s:
        rows = s.execute(select(Channel.name, RelevanceScore.total, RelevanceScore.classification,
                                RelevanceScore.topic_score, RelevanceScore.title_score, RelevanceScore.description_score,
                                RelevanceScore.audience_score, RelevanceScore.freshness_score)
                         .join(Channel, RelevanceScore.channel_id == Channel.id)).all()
    return pd.DataFrame(rows, columns=["channel", "total", "classification", "topic", "title", "description",
                                       "audience", "freshness"])


def score_histogram(df: pd.DataFrame, bins: int = 10) -> pd.DataFrame:
    if df.empty:
        return df
    edges = list(range(0, 101, 100 // bins))
    cut = pd.cut(df["total"], bins=edges, include_lowest=True, right=False)
    out = df.assign(bucket=cut.astype(str)).groupby(["bucket", "channel"], observed=True).size().unstack(fill_value=0)
    return out


def campaign_performance(db: Database) -> pd.DataFrame:
    with db.session() as s:
        disc = dict(s.execute(select(DiscoveredVideo.campaign_id, func.count()).group_by(DiscoveredVideo.campaign_id)).all())
        rel = dict(s.execute(select(RelevanceScore.campaign_id, func.count())
                             .where(RelevanceScore.classification.in_([HIGH, REVIEW])).group_by(RelevanceScore.campaign_id)).all())
        drafts = s.execute(select(
            CommentDraft.campaign_id, func.count(),
            func.sum(case((CommentDraft.status.in_(["approved", "published"]), 1), else_=0)),
            func.sum(case((CommentDraft.status == "rejected", 1), else_=0)),
        ).group_by(CommentDraft.campaign_id)).all()
        drafts = {r[0]: r[1:] for r in drafts}
        pub = dict(s.execute(select(PublishedComment.campaign_id, func.count())
                             .where(PublishedComment.status == "published").group_by(PublishedComment.campaign_id)).all())
        latest = (select(EngagementMetric.published_comment_id, func.max(EngagementMetric.captured_on).label("d"))
                  .group_by(EngagementMetric.published_comment_id).subquery())
        eng = s.execute(
            select(PublishedComment.campaign_id, func.sum(EngagementMetric.like_count), func.sum(EngagementMetric.reply_count))
            .join(EngagementMetric, EngagementMetric.published_comment_id == PublishedComment.id)
            .join(latest, (latest.c.published_comment_id == EngagementMetric.published_comment_id) & (latest.c.d == EngagementMetric.captured_on))
            .group_by(PublishedComment.campaign_id)).all()
        eng = {r[0]: r[1:] for r in eng}
        camps = s.execute(select(Campaign.id, Channel.name, Campaign.name, Campaign.enabled)
                          .join(Channel, Campaign.channel_id == Channel.id)).all()
    out = []
    for cid, ch, name, enabled in camps:
        d_total, d_appr, d_rej = drafts.get(cid, (0, 0, 0))
        likes, replies = eng.get(cid, (0, 0))
        n_disc, n_rel = disc.get(cid, 0), rel.get(cid, 0)
        reviewed = (d_appr or 0) + (d_rej or 0)
        out.append({
            "channel": ch, "campaign": name, "enabled": enabled, "discovered": n_disc, "relevant": n_rel,
            "relevance_rate": round(n_rel / n_disc, 2) if n_disc else 0.0, "drafts": d_total or 0,
            "approved": d_appr or 0, "rejected": d_rej or 0,
            "approval_rate": round((d_appr or 0) / reviewed, 2) if reviewed else 0.0,
            "published": pub.get(cid, 0), "likes": likes or 0, "replies": replies or 0,
        })
    return pd.DataFrame(out)


def keyword_performance(db: Database, channel_id: int | None = None) -> pd.DataFrame:
    with db.session() as s:
        q = (select(Channel.name, Keyword.term, Keyword.enabled, Keyword.last_searched_at,
                    func.count(DiscoveredVideo.id),
                    func.sum(case((RelevanceScore.classification.in_([HIGH, REVIEW]), 1), else_=0)),
                    func.avg(RelevanceScore.total))
             .join(Channel, Keyword.channel_id == Channel.id)
             .outerjoin(DiscoveredVideo, DiscoveredVideo.keyword_id == Keyword.id)
             .outerjoin(RelevanceScore, RelevanceScore.discovered_video_id == DiscoveredVideo.id)
             .group_by(Keyword.id))
        if channel_id:
            q = q.where(Keyword.channel_id == channel_id)
        rows = s.execute(q).all()
    df = pd.DataFrame(rows, columns=["channel", "keyword", "enabled", "last_searched", "discovered", "relevant", "avg_score"])
    if not df.empty:
        df["relevant"] = df["relevant"].fillna(0).astype(int)
        df["yield"] = (df["relevant"] / df["discovered"].where(df["discovered"] > 0)).fillna(0).round(2)
        df["avg_score"] = df["avg_score"].round(1)
    return df


def content_opportunities(db: Database, channel_id: int | None = None, limit: int = 25) -> dict[str, pd.DataFrame]:
    """Opportunities found by the commenting workflow's own data:
    high-scoring videos not yet engaged with, and creators who repeatedly publish in our niche."""
    with db.session() as s:
        q = (select(Channel.name, DiscoveredVideo.title, DiscoveredVideo.yt_channel_title, DiscoveredVideo.view_count,
                    DiscoveredVideo.comment_count, RelevanceScore.total, DiscoveredVideo.url, DiscoveredVideo.status)
             .join(RelevanceScore, RelevanceScore.discovered_video_id == DiscoveredVideo.id)
             .join(Channel, DiscoveredVideo.channel_id == Channel.id)
             .where(RelevanceScore.classification.in_([HIGH, REVIEW]), ~DiscoveredVideo.draft.has())
             .order_by(RelevanceScore.total.desc(), DiscoveredVideo.view_count.desc()).limit(limit))
        if channel_id:
            q = q.where(DiscoveredVideo.channel_id == channel_id)
        open_videos = pd.DataFrame(s.execute(q).all(), columns=["channel", "title", "creator", "views", "comments", "score", "url", "status"])
        q2 = (select(Channel.name, DiscoveredVideo.yt_channel_title, DiscoveredVideo.yt_channel_id,
                     func.count(DiscoveredVideo.id), func.avg(RelevanceScore.total), func.sum(DiscoveredVideo.view_count))
              .join(RelevanceScore, RelevanceScore.discovered_video_id == DiscoveredVideo.id)
              .join(Channel, DiscoveredVideo.channel_id == Channel.id)
              .where(RelevanceScore.classification.in_([HIGH, REVIEW]))
              .group_by(Channel.name, DiscoveredVideo.yt_channel_id)
              .order_by(func.count(DiscoveredVideo.id).desc()).limit(limit))
        if channel_id:
            q2 = q2.where(DiscoveredVideo.channel_id == channel_id)
        creators = pd.DataFrame(s.execute(q2).all(), columns=["channel", "creator", "creator_id", "relevant_videos", "avg_score", "total_views"])
    if not creators.empty:
        creators["avg_score"] = creators["avg_score"].round(1)
        creators["url"] = "https://www.youtube.com/channel/" + creators["creator_id"]
    return {"open_videos": open_videos, "creators": creators}


def publication_log(db: Database, channel_id: int | None = None) -> pd.DataFrame:
    with db.session() as s:
        q = (select(PublishedComment.id, Channel.name, DiscoveredVideo.title, PublishedComment.status,
                    PublishedComment.published_at, PublishedComment.attempts, PublishedComment.error_code,
                    PublishedComment.error_message, PublishedComment.comment_thread_id, DiscoveredVideo.url,
                    PublishedComment.text_published)
             .join(Channel, PublishedComment.channel_id == Channel.id)
             .join(CommentDraft, PublishedComment.draft_id == CommentDraft.id)
             .join(DiscoveredVideo, CommentDraft.discovered_video_id == DiscoveredVideo.id)
             .order_by(PublishedComment.last_attempt_at.desc()))
        if channel_id:
            q = q.where(PublishedComment.channel_id == channel_id)
        rows = s.execute(q).all()
    return pd.DataFrame(rows, columns=["id", "channel", "video", "status", "published_at", "attempts", "error_code",
                                       "error_message", "thread_id", "url", "text"])
