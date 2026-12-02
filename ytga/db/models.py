"""SQLAlchemy ORM schema.

Every row is linked to a ``channels`` row (directly or through a campaign) so
multiple YouTube channels can live side by side in one database. Unique
constraints prevent duplicate discovery, duplicate drafts and — importantly —
more than one published comment per (our channel, YouTube video).
"""
from __future__ import annotations

from datetime import date, datetime, timezone

from sqlalchemy import (
    JSON,
    Boolean,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


class Base(DeclarativeBase):
    pass


# --------------------------------------------------------------------------- #
# Channels, campaigns, keywords
# --------------------------------------------------------------------------- #
class Channel(Base):
    __tablename__ = "channels"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    slug: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    youtube_channel_id: Mapped[str | None] = mapped_column(String(64), unique=True)
    channel_url: Mapped[str | None] = mapped_column(String(500))
    description: Mapped[str] = mapped_column(Text, default="")
    tone: Mapped[str] = mapped_column(String(200), default="")
    tone_guidelines: Mapped[str] = mapped_column(Text, default="")
    template_set: Mapped[str] = mapped_column(String(64), default="")
    topics: Mapped[list] = mapped_column(JSON, default=list)
    concepts: Mapped[dict] = mapped_column(JSON, default=dict)
    audience: Mapped[dict] = mapped_column(JSON, default=dict)
    negative_keywords: Mapped[list] = mapped_column(JSON, default=list)
    allow_links: Mapped[bool] = mapped_column(Boolean, default=False)
    utm_campaign: Mapped[str | None] = mapped_column(String(100))
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)

    campaigns: Mapped[list["Campaign"]] = relationship(back_populates="channel", cascade="all, delete-orphan")

    def __repr__(self) -> str:  # pragma: no cover
        return f"<Channel {self.slug}>"


class Campaign(Base):
    __tablename__ = "campaigns"
    __table_args__ = (UniqueConstraint("channel_id", "name", name="uq_campaign_channel_name"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    channel_id: Mapped[int] = mapped_column(ForeignKey("channels.id", ondelete="CASCADE"), nullable=False)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    description: Mapped[str] = mapped_column(Text, default="")
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    search_limit: Mapped[int] = mapped_column(Integer, default=25)
    max_age_days: Mapped[int] = mapped_column(Integer, default=180)
    region_code: Mapped[str | None] = mapped_column(String(8))
    relevance_language: Mapped[str | None] = mapped_column(String(8))
    search_order: Mapped[str] = mapped_column(String(20), default="relevance")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    channel: Mapped[Channel] = relationship(back_populates="campaigns")
    keywords: Mapped[list["Keyword"]] = relationship(back_populates="campaign", cascade="all, delete-orphan")


class Keyword(Base):
    __tablename__ = "keywords"
    __table_args__ = (UniqueConstraint("campaign_id", "term", name="uq_keyword_campaign_term"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    channel_id: Mapped[int] = mapped_column(ForeignKey("channels.id", ondelete="CASCADE"), nullable=False)
    campaign_id: Mapped[int] = mapped_column(ForeignKey("campaigns.id", ondelete="CASCADE"), nullable=False)
    term: Mapped[str] = mapped_column(String(200), nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    last_searched_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    campaign: Mapped[Campaign] = relationship(back_populates="keywords")


# --------------------------------------------------------------------------- #
# Discovery & relevance
# --------------------------------------------------------------------------- #
class DiscoveredVideo(Base):
    __tablename__ = "discovered_videos"
    __table_args__ = (
        UniqueConstraint("channel_id", "video_id", name="uq_video_per_channel"),
        Index("ix_discovered_status", "channel_id", "status"),
        Index("ix_discovered_fingerprint", "channel_id", "title_fingerprint"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    channel_id: Mapped[int] = mapped_column(ForeignKey("channels.id", ondelete="CASCADE"), nullable=False)
    campaign_id: Mapped[int] = mapped_column(ForeignKey("campaigns.id", ondelete="CASCADE"), nullable=False)
    keyword_id: Mapped[int | None] = mapped_column(ForeignKey("keywords.id", ondelete="SET NULL"))
    video_id: Mapped[str] = mapped_column(String(32), nullable=False)
    title: Mapped[str] = mapped_column(String(500), nullable=False)
    description: Mapped[str] = mapped_column(Text, default="")
    yt_channel_title: Mapped[str] = mapped_column(String(300), default="")
    yt_channel_id: Mapped[str] = mapped_column(String(64), default="")
    published_at: Mapped[datetime | None] = mapped_column(DateTime)
    url: Mapped[str] = mapped_column(String(300), nullable=False)
    tags: Mapped[list] = mapped_column(JSON, default=list)
    category_id: Mapped[str | None] = mapped_column(String(8))
    default_language: Mapped[str | None] = mapped_column(String(16))
    default_audio_language: Mapped[str | None] = mapped_column(String(16))
    duration: Mapped[str | None] = mapped_column(String(32))
    view_count: Mapped[int | None] = mapped_column(Integer)
    like_count: Mapped[int | None] = mapped_column(Integer)
    comment_count: Mapped[int | None] = mapped_column(Integer)
    comments_enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    made_for_kids: Mapped[bool] = mapped_column(Boolean, default=False)
    title_fingerprint: Mapped[str] = mapped_column(String(64), default="")
    duplicate_of_id: Mapped[int | None] = mapped_column(ForeignKey("discovered_videos.id", ondelete="SET NULL"))
    status: Mapped[str] = mapped_column(String(20), default="new")  # new|scored|discarded|duplicate|drafted
    discovered_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    score: Mapped["RelevanceScore | None"] = relationship(back_populates="video", uselist=False, cascade="all, delete-orphan")
    draft: Mapped["CommentDraft | None"] = relationship(back_populates="video", uselist=False, cascade="all, delete-orphan")


class RelevanceScore(Base):
    __tablename__ = "relevance_scores"
    __table_args__ = (UniqueConstraint("discovered_video_id", name="uq_score_video"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    discovered_video_id: Mapped[int] = mapped_column(ForeignKey("discovered_videos.id", ondelete="CASCADE"), nullable=False)
    channel_id: Mapped[int] = mapped_column(ForeignKey("channels.id", ondelete="CASCADE"), nullable=False)
    campaign_id: Mapped[int] = mapped_column(ForeignKey("campaigns.id", ondelete="CASCADE"), nullable=False)
    topic_score: Mapped[float] = mapped_column(Float, default=0)
    title_score: Mapped[float] = mapped_column(Float, default=0)
    description_score: Mapped[float] = mapped_column(Float, default=0)
    audience_score: Mapped[float] = mapped_column(Float, default=0)
    freshness_score: Mapped[float] = mapped_column(Float, default=0)
    total: Mapped[float] = mapped_column(Float, default=0)
    classification: Mapped[str] = mapped_column(String(20), default="discard")  # highly_relevant|needs_review|discard
    rationale: Mapped[dict] = mapped_column(JSON, default=dict)
    engine_version: Mapped[str] = mapped_column(String(20), default="1")
    scored_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    video: Mapped[DiscoveredVideo] = relationship(back_populates="score")


# --------------------------------------------------------------------------- #
# Comments: drafts → approvals → published → metrics
# --------------------------------------------------------------------------- #
class CommentDraft(Base):
    __tablename__ = "comment_drafts"
    __table_args__ = (
        UniqueConstraint("discovered_video_id", name="uq_draft_video"),
        Index("ix_draft_status", "channel_id", "status"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    discovered_video_id: Mapped[int] = mapped_column(ForeignKey("discovered_videos.id", ondelete="CASCADE"), nullable=False)
    channel_id: Mapped[int] = mapped_column(ForeignKey("channels.id", ondelete="CASCADE"), nullable=False)
    campaign_id: Mapped[int] = mapped_column(ForeignKey("campaigns.id", ondelete="CASCADE"), nullable=False)
    suggested_text: Mapped[str] = mapped_column(Text, nullable=False)
    edited_text: Mapped[str | None] = mapped_column(Text)
    resource_url: Mapped[str | None] = mapped_column(String(500))
    # When the link points to one of our own videos: which one, and the short line shown before the URL.
    own_video_id: Mapped[int | None] = mapped_column(ForeignKey("own_videos.id", ondelete="SET NULL"))
    resource_note: Mapped[str | None] = mapped_column(Text)
    source: Mapped[str] = mapped_column(String(20), default="template")  # template|llm|manual
    template_id: Mapped[str | None] = mapped_column(String(64))
    grounding: Mapped[dict] = mapped_column(JSON, default=dict)
    # pending_review | approved | rejected | published | failed
    status: Mapped[str] = mapped_column(String(20), default="pending_review")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)

    video: Mapped[DiscoveredVideo] = relationship(back_populates="draft")
    approvals: Mapped[list["Approval"]] = relationship(back_populates="draft", cascade="all, delete-orphan")
    published: Mapped["PublishedComment | None"] = relationship(back_populates="draft", uselist=False)

    @property
    def final_text(self) -> str:
        return (self.edited_text or self.suggested_text).strip()


class OwnVideo(Base):
    """A video from one of OUR channels that may be suggested as a related resource."""

    __tablename__ = "own_videos"
    __table_args__ = (UniqueConstraint("channel_id", "video_id", name="uq_own_video_per_channel"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    channel_id: Mapped[int] = mapped_column(ForeignKey("channels.id", ondelete="CASCADE"), nullable=False)
    video_id: Mapped[str] = mapped_column(String(32), nullable=False)
    title: Mapped[str] = mapped_column(String(500), nullable=False)
    summary: Mapped[str] = mapped_column(Text, default="")        # one line written/edited by you
    description: Mapped[str] = mapped_column(Text, default="")
    tags: Mapped[list] = mapped_column(JSON, default=list)
    url: Mapped[str] = mapped_column(String(300), nullable=False)
    published_at: Mapped[datetime | None] = mapped_column(DateTime)
    view_count: Mapped[int | None] = mapped_column(Integer)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class Approval(Base):
    """Audit trail of every review decision."""

    __tablename__ = "approvals"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    draft_id: Mapped[int] = mapped_column(ForeignKey("comment_drafts.id", ondelete="CASCADE"), nullable=False)
    channel_id: Mapped[int] = mapped_column(ForeignKey("channels.id", ondelete="CASCADE"), nullable=False)
    action: Mapped[str] = mapped_column(String(20), nullable=False)  # edit|approve|reject|reopen
    notes: Mapped[str] = mapped_column(Text, default="")
    reviewer: Mapped[str] = mapped_column(String(100), default="local-user")
    text_snapshot: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    draft: Mapped[CommentDraft] = relationship(back_populates="approvals")


class PublishedComment(Base):
    __tablename__ = "published_comments"
    __table_args__ = (
        UniqueConstraint("draft_id", name="uq_published_draft"),
        # Never comment more than once on the same video from the same channel.
        UniqueConstraint("channel_id", "youtube_video_id", name="uq_published_channel_video"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    draft_id: Mapped[int] = mapped_column(ForeignKey("comment_drafts.id", ondelete="CASCADE"), nullable=False)
    channel_id: Mapped[int] = mapped_column(ForeignKey("channels.id", ondelete="CASCADE"), nullable=False)
    campaign_id: Mapped[int] = mapped_column(ForeignKey("campaigns.id", ondelete="CASCADE"), nullable=False)
    youtube_video_id: Mapped[str] = mapped_column(String(32), nullable=False)
    comment_thread_id: Mapped[str | None] = mapped_column(String(100))
    text_published: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(20), default="pending")  # pending|published|failed
    error_code: Mapped[str | None] = mapped_column(String(100))
    error_message: Mapped[str | None] = mapped_column(Text)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    published_at: Mapped[datetime | None] = mapped_column(DateTime)
    last_attempt_at: Mapped[datetime | None] = mapped_column(DateTime)

    draft: Mapped[CommentDraft] = relationship(back_populates="published")
    metrics: Mapped[list["EngagementMetric"]] = relationship(back_populates="published_comment", cascade="all, delete-orphan")


class EngagementMetric(Base):
    __tablename__ = "engagement_metrics"
    __table_args__ = (UniqueConstraint("published_comment_id", "captured_on", name="uq_metric_day"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    published_comment_id: Mapped[int] = mapped_column(ForeignKey("published_comments.id", ondelete="CASCADE"), nullable=False)
    channel_id: Mapped[int] = mapped_column(ForeignKey("channels.id", ondelete="CASCADE"), nullable=False)
    captured_on: Mapped[date] = mapped_column(Date, nullable=False)
    like_count: Mapped[int] = mapped_column(Integer, default=0)
    reply_count: Mapped[int] = mapped_column(Integer, default=0)
    still_visible: Mapped[bool] = mapped_column(Boolean, default=True)
    captured_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    published_comment: Mapped[PublishedComment] = relationship(back_populates="metrics")


# --------------------------------------------------------------------------- #
# Operational tables
# --------------------------------------------------------------------------- #
class ApiQuotaUsage(Base):
    __tablename__ = "api_quota_usage"
    __table_args__ = (UniqueConstraint("quota_day", "operation", name="uq_quota_day_op"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    quota_day: Mapped[date] = mapped_column(Date, nullable=False)  # Pacific-time day (YouTube resets at PT midnight)
    operation: Mapped[str] = mapped_column(String(64), nullable=False)
    units: Mapped[int] = mapped_column(Integer, default=0)
    calls: Mapped[int] = mapped_column(Integer, default=0)


class DiscoveryRun(Base):
    __tablename__ = "discovery_runs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    channel_id: Mapped[int] = mapped_column(ForeignKey("channels.id", ondelete="CASCADE"), nullable=False)
    campaign_id: Mapped[int | None] = mapped_column(ForeignKey("campaigns.id", ondelete="CASCADE"))
    started_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime)
    keywords_searched: Mapped[int] = mapped_column(Integer, default=0)
    videos_found: Mapped[int] = mapped_column(Integer, default=0)
    videos_new: Mapped[int] = mapped_column(Integer, default=0)
    quota_used: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(String(20), default="running")  # running|success|partial|failed
    error: Mapped[str | None] = mapped_column(Text)


class InsightReport(Base):
    """Output of the competitor / content-discovery module (independent of commenting)."""

    __tablename__ = "insight_reports"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    channel_id: Mapped[int] = mapped_column(ForeignKey("channels.id", ondelete="CASCADE"), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    window_days: Mapped[int] = mapped_column(Integer, default=90)
    payload: Mapped[dict] = mapped_column(JSON, default=dict)
