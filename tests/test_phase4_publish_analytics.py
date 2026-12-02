"""Phase 4: publishing, engagement metrics, analytics, competitor & content discovery, pipeline."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from fakes import http_error, make_video
from ytga.analytics import reports
from ytga.db.models import CommentDraft, DiscoveredVideo, EngagementMetric, InsightReport, PublishedComment
from ytga.insights.analysis import VideoStat, content_gaps, emerging_topics, popular_videos, top_creators, video_ideas
from ytga.scheduler import Scheduler, run_pipeline
from ytga.youtube.errors import PublishBlockedError


@pytest.fixture
def app(ctx):
    # Pretend each channel has authorised OAuth; the fake service stands in for the API.
    ctx.__dict__["oauth"] = SimpleNamespace(load_credentials=lambda slug: object(), has_token=lambda slug: True)
    return ctx


def _approved_draft(app, slug="beyond-your-screen") -> int:
    run_pipeline(app, [slug])
    item = app.review().queue(channel_slug=slug)[0]
    app.review().approve(item.draft_id)
    return item.draft_id


# ------------------------------------------------------------- publishing
def test_publish_approved_comment(app, fake_yt):
    draft_id = _approved_draft(app)
    out = app.publisher().publish(draft_id)
    assert out.ok and out.thread_id
    assert len(fake_yt.inserted) == 1
    with app.db.session() as s:
        d = s.get(CommentDraft, draft_id)
        pc = s.scalar(select(PublishedComment).where(PublishedComment.draft_id == draft_id))
        assert d.status == "published" and pc.status == "published" and pc.attempts == 1
        assert pc.text_published == d.final_text
        # token identity was stored on first publish
        from ytga.db.models import Channel
        assert s.get(Channel, d.channel_id).youtube_channel_id == fake_yt.my_channel["id"]


def test_cannot_publish_unapproved(app):
    run_pipeline(app, ["beyond-your-screen"])
    item = app.review().queue(channel_slug="beyond-your-screen")[0]
    with pytest.raises(PublishBlockedError, match="approved"):
        app.publisher().publish(item.draft_id)


def test_no_double_publish(app, fake_yt):
    draft_id = _approved_draft(app)
    app.publisher().publish(draft_id)
    with pytest.raises(PublishBlockedError):
        app.publisher().publish(draft_id)
    assert len(fake_yt.inserted) == 1


def test_daily_cap_and_spacing(app):
    run_pipeline(app, ["beyond-your-screen"])
    ids = [i.draft_id for i in app.review().queue(channel_slug="beyond-your-screen")]
    for i in ids:
        app.review().approve(i)
    pub = app.publisher()
    pub.max_per_day = 1
    assert pub.publish(ids[0]).ok
    assert any("daily limit" in p for p in pub.preflight(ids[1]))
    pub.max_per_day, pub.min_interval = 10, 3600
    assert any("wait" in p for p in pub.preflight(ids[1]))


def test_publish_failure_is_recorded_and_not_retried(app, fake_yt):
    draft_id = _approved_draft(app)
    fake_yt.fail_next("commentThreads.insert", http_error(503, "backendError"))
    out = app.publisher().publish(draft_id)
    assert not out.ok and out.error_code == "backendError"
    assert len([c for c in fake_yt.calls if c[0] == "commentThreads.insert"]) == 1  # no automatic retry
    with app.db.session() as s:
        pc = s.scalar(select(PublishedComment).where(PublishedComment.draft_id == draft_id))
        assert pc.status == "failed" and pc.error_code == "backendError" and pc.error_message
        assert s.get(CommentDraft, draft_id).status == "failed"
    # reviewer reopens + re-approves, then a manual retry succeeds and updates the same row
    app.review().reopen(draft_id)
    app.review().approve(draft_id)
    assert app.publisher().publish(draft_id).ok
    with app.db.session() as s:
        pc = s.scalar(select(PublishedComment).where(PublishedComment.draft_id == draft_id))
        assert pc.status == "published" and pc.attempts == 2


def test_comments_disabled_detected_at_publish(app, fake_yt):
    draft_id = _approved_draft(app)
    with app.db.session() as s:
        vid = s.get(DiscoveredVideo, s.get(CommentDraft, draft_id).discovered_video_id).video_id
    fake_yt.videos_db[vid]["statistics"].pop("commentCount")
    out = app.publisher().publish(draft_id)
    assert not out.ok and out.error_code == "commentsDisabled"
    assert fake_yt.inserted == []


def test_wrong_channel_token_blocks_publish(app, fake_yt):
    draft_id = _approved_draft(app)
    with app.db.session() as s:
        from ytga.db.models import Channel
        s.get(Channel, s.get(CommentDraft, draft_id).channel_id).youtube_channel_id = "UC" + "q" * 22
    out = app.publisher().publish(draft_id)
    assert not out.ok and out.error_code == "channelMismatch" and fake_yt.inserted == []


def test_resource_url_appended_only_when_allowed(app, fake_yt):
    draft_id = _approved_draft(app)
    with app.db.session() as s:
        from ytga.db.models import Channel
        s.scalar(select(Channel).where(Channel.slug == "beyond-your-screen")).allow_links = True
    app.review().set_resource_url(draft_id, "https://www.youtube.com/@BeyondYourScreen", confirm_relevant=True)
    app.review().approve(draft_id)
    app.publisher().publish(draft_id)
    text = fake_yt.inserted[0]["snippet"]["topLevelComment"]["snippet"]["textOriginal"]
    assert text.endswith("https://www.youtube.com/@BeyondYourScreen")


def test_engagement_metrics(app, fake_yt):
    draft_id = _approved_draft(app)
    out = app.publisher().publish(draft_id)
    fake_yt.threads[out.thread_id]["snippet"]["totalReplyCount"] = 3
    fake_yt.threads[out.thread_id]["snippet"]["topLevelComment"]["snippet"]["likeCount"] = 7
    assert app.publisher().refresh_metrics("beyond-your-screen") == 1
    app.publisher().refresh_metrics("beyond-your-screen")  # same day → updated, not duplicated
    with app.db.session() as s:
        ms = s.scalars(select(EngagementMetric)).all()
        assert len(ms) == 1 and ms[0].like_count == 7 and ms[0].reply_count == 3 and ms[0].still_visible


# --------------------------------------------------------------- analytics
def test_analytics_reports(app):
    draft_id = _approved_draft(app)
    app.publisher().publish(draft_id)
    ov = reports.overview(app.db)
    assert ov["channels"] == 2 and ov["videos_discovered"] >= 4 and ov["published_comments"] == 1
    assert ov["relevant_videos"] >= 2
    assert not reports.discovery_stats(app.db).empty
    dist = reports.relevance_distribution(app.db)
    assert set(dist["classification"]) >= {"highly_relevant", "discard"}
    assert not reports.score_histogram(dist).empty
    camp = reports.campaign_performance(app.db)
    assert camp["published"].sum() == 1 and camp["discovered"].sum() == ov["videos_discovered"]
    kw = reports.keyword_performance(app.db)
    assert "yield" in kw.columns
    opp = reports.content_opportunities(app.db)
    assert {"open_videos", "creators"} <= set(opp)
    log = reports.publication_log(app.db)
    assert log.iloc[0]["status"] == "published"


# ----------------------------------------------------------------- insights
NOW = datetime.now(timezone.utc)


def _vs(i, title, ch, days, views, tags=()):
    return VideoStat(f"V{i:010d}", title, ch, f"Creator {ch}", NOW - timedelta(days=days), views, views // 20, views // 100, list(tags))


def test_insight_analysis_functions():
    vids = [
        _vs(1, "AI agents explained", "UC1", 5, 50_000), _vs(2, "Building AI agents with Python", "UC1", 10, 20_000),
        _vs(3, "AI agents in production", "UC2", 12, 80_000), _vs(4, "Neural network basics", "UC3", 200, 30_000),
        _vs(5, "Neural network training tips", "UC3", 150, 10_000), _vs(6, "Rust for beginners", "UC4", 100, 5_000),
    ]
    creators = top_creators(vids, NOW)
    assert creators[0]["channel_id"] in {"UC1", "UC3"} and creators[0]["videos_in_niche"] == 2
    assert popular_videos(vids, NOW)[0]["title"] == "AI agents explained"  # 10k views/day beats 6.7k
    emerging = emerging_topics(vids, NOW)
    assert any("agent" in e["topic"] for e in emerging)
    assert not any("neural" in e["topic"] for e in emerging)
    gaps = content_gaps(vids, NOW, {"artificial intelligence": ["AI agents", "neural network"],
                                    "software development": ["Rust"]}, own_titles=["Neural network deep dive"])
    by_term = {g["term"]: g for g in gaps}
    assert by_term["neural network"]["covered_by_us"] is True
    assert by_term["AI agents"]["gap_score"] > by_term["neural network"]["gap_score"]
    ideas = video_ideas(gaps, emerging, "analytical")
    assert ideas and all(i["idea"] for i in ideas)
    assert not any(i["based_on"] == "neural network" for i in ideas)  # already covered by us


def test_insights_service_is_independent(app, fake_yt):
    fake_yt.search_map.update({"technology": ["AAAAAAAAAA1", "AAAAAAAAAA3"], "artificial intelligence": ["AAAAAAAAAA1"]})
    payload = app.insights().analyze("beyond-your-screen", max_queries=3)
    assert payload["videos_analyzed"] >= 2 and payload["creators"]
    assert {"popular_videos", "emerging_topics", "content_gaps", "video_ideas"} <= set(payload)
    with app.db.session() as s:
        assert s.scalars(select(InsightReport)).first() is not None
        assert s.scalars(select(DiscoveredVideo)).first() is None  # commenting workflow untouched
    orders = {p.get("order") for op, p in fake_yt.calls if op == "search.list"}
    assert orders == {"viewCount"}


# ----------------------------------------------------------------- pipeline
def test_pipeline_never_publishes(app, fake_yt):
    rep = run_pipeline(app)
    assert set(rep.channels) == {"beyond-your-screen", "culture-of-india"}
    assert rep.channels["beyond-your-screen"]["drafts"]["created"] >= 1
    assert fake_yt.inserted == []


def test_scheduler_runs_and_stops(app, fake_yt):
    sched = Scheduler(app, interval_minutes=15)
    assert sched.run_forever(sleep=lambda _: None, max_runs=2) == 2
    assert fake_yt.inserted == []
