"""Phase 1: configuration, multi-channel support, persistence, auth storage, API client, discovery."""
from __future__ import annotations

import json
import os
import stat
from datetime import datetime, timezone

import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from fakes import http_error
from ytga.channels.config_schema import ChannelConfig, ChannelsFile
from ytga.channels.service import ChannelService
from ytga.db.models import Campaign, Channel, DiscoveredVideo, DiscoveryRun, Keyword
from ytga.discovery.engine import DiscoveryEngine
from ytga.logging_setup import redact
from ytga.youtube.auth import FileTokenStore, OAuthManager
from ytga.youtube.client import YouTubeClient
from ytga.youtube.errors import (
    AuthRequiredError,
    ChannelMismatchError,
    CommentsDisabledError,
    QuotaExceededError,
    RateLimitError,
    classify_http_error,
)
from ytga.youtube.quota import QuotaManager, quota_day
from ytga.youtube.validators import SearchResult, VideoDetails, parse_items


# ----------------------------------------------------------------- config
def test_example_config_loads_two_channels(ctx):
    with ctx.db.session() as s:
        chans = ChannelService(s).list_channels()
        assert {c.slug for c in chans} == {"beyond-your-screen", "culture-of-india"}
        bys = ChannelService(s).require("beyond-your-screen")
        assert "artificial intelligence" in bys.topics
        assert len(bys.campaigns) == 2
        assert all(k.channel_id == bys.id for c in bys.campaigns for k in c.keywords)


def test_sync_is_idempotent(ctx, settings):
    with ctx.db.session() as s:
        ChannelService(s).sync_from_file(settings.channels_file)
        ChannelService(s).sync_from_file(settings.channels_file)
    with ctx.db.session() as s:
        assert s.scalar(select(func.count(Channel.id))) == 2
        assert s.scalar(select(func.count(Campaign.id))) == 4
        n_kw = s.scalar(select(func.count(Keyword.id)))
        assert n_kw == 13


def test_add_new_channel_without_code_changes(ctx):
    cfg = ChannelConfig(slug="space-science", name="Space Science", topics=["astronomy"],
                        campaigns=[{"name": "Main", "keywords": ["black holes explained"]}])
    with ctx.db.session() as s:
        ChannelService(s).upsert_channel(cfg)
    with ctx.db.session() as s:
        ch = ChannelService(s).require("space-science")
        assert ch.campaigns[0].keywords[0].term == "black holes explained"


def test_config_validation_rejects_bad_values():
    with pytest.raises(ValueError):
        ChannelConfig(slug="Bad Slug!", name="x")
    with pytest.raises(ValueError):
        ChannelConfig(slug="ok", name="x", youtube_channel_id="not-a-channel")
    with pytest.raises(ValueError):
        ChannelConfig(slug="ok", name="x", channel_url="http://insecure")
    with pytest.raises(ValueError):
        ChannelsFile(channels=[ChannelConfig(slug="dup", name="a"), ChannelConfig(slug="dup", name="b")])


def test_set_keywords_replace_disables_missing(ctx):
    with ctx.db.session() as s:
        svc = ChannelService(s)
        camp = svc.require("beyond-your-screen").campaigns[0]
        active = svc.set_keywords(camp, ["AI agents explained", "brand new keyword"])
        assert {k.term for k in active} == {"AI agents explained", "brand new keyword"}


def test_disable_channel(ctx):
    with ctx.db.session() as s:
        ChannelService(s).set_enabled("culture-of-india", False)
    with ctx.db.session() as s:
        assert [c.slug for c in ChannelService(s).list_channels(enabled_only=True)] == ["beyond-your-screen"]


# ------------------------------------------------------------- validation
def test_validators_skip_malformed_items():
    items = [
        {"id": {"kind": "youtube#video", "videoId": "AAAAAAAAAA1"}, "snippet": {"title": "Fish &amp; chips"}},
        {"id": {"kind": "youtube#video", "videoId": "bad"}, "snippet": {"title": "x"}},
        {"id": {"kind": "youtube#channel"}},
        "not-a-dict",
    ]
    out = parse_items(items, SearchResult)
    assert len(out) == 1 and out[0].title == "Fish & chips"


def test_video_details_detects_disabled_comments():
    v = VideoDetails.from_api({"id": "AAAAAAAAAA1", "snippet": {"title": "t"}, "statistics": {"viewCount": "5"}})
    assert v.comments_enabled is False and v.view_count == 5


# ----------------------------------------------------------------- errors
def test_error_classification():
    assert isinstance(classify_http_error(http_error(403, "quotaExceeded")), QuotaExceededError)
    assert isinstance(classify_http_error(http_error(403, "rateLimitExceeded")), RateLimitError)
    assert isinstance(classify_http_error(http_error(403, "commentsDisabled")), CommentsDisabledError)
    assert isinstance(classify_http_error(http_error(401, "authError")), AuthRequiredError)
    assert classify_http_error(http_error(503, "backendError")).retryable


def test_redaction():
    assert "abcdefghijkl" not in redact("GET https://x/?key=abcdefghijklmnop")
    assert "secretvalue" not in redact('"refresh_token": "1//secretvalue123"')


# ------------------------------------------------------------------ quota
def test_quota_budget_and_publish_reserve(db):
    q = QuotaManager(db, daily_limit=300, publish_reserve=100)
    q.ensure("search.list")
    q.record("search.list")
    q.record("search.list")
    assert q.used_today() == 200
    with pytest.raises(QuotaExceededError):
        q.ensure("search.list")                    # discovery blocked by reserve
    assert q.ensure("commentThreads.insert", purpose="publish") == 50  # publishing still allowed


def test_quota_day_uses_pacific_time():
    # 2026-03-01 07:30 UTC is still Feb 28 in Los Angeles
    from zoneinfo import ZoneInfo
    assert str(quota_day(datetime(2026, 3, 1, 7, 30, tzinfo=ZoneInfo("UTC")))) == "2026-02-28"


def test_client_retries_rate_limit_then_succeeds(db, fake_yt):
    sleeps = []
    client = YouTubeClient(fake_yt, QuotaManager(db), sleep=sleeps.append)
    fake_yt.fail_next("search.list", http_error(403, "rateLimitExceeded"), times=2)
    res = client.search_videos("AI agents explained", max_results=5)
    assert len(res) == 3 and len(sleeps) == 2


def test_client_stops_on_quota_exceeded(db, fake_yt):
    q = QuotaManager(db, daily_limit=10_000, publish_reserve=0)
    client = YouTubeClient(fake_yt, q, sleep=lambda _: None)
    fake_yt.fail_next("search.list", http_error(403, "quotaExceeded"))
    with pytest.raises(QuotaExceededError):
        client.search_videos("AI agents explained")
    assert q.remaining() == 0


# ---------------------------------------------------------------- auth
def test_file_token_store_permissions(tmp_path):
    store = FileTokenStore(tmp_path / "tok")
    store.save("my-channel", json.dumps({"token": "x"}))
    p = tmp_path / "tok" / "my-channel.json"
    assert p.exists() and store.exists("my-channel")
    if os.name == "posix":
        assert stat.S_IMODE(p.stat().st_mode) == 0o600
    store.delete("my-channel")
    assert not store.exists("my-channel")


def test_missing_token_requires_auth(tmp_path):
    mgr = OAuthManager(tmp_path / "client_secret.json", FileTokenStore(tmp_path))
    with pytest.raises(AuthRequiredError):
        mgr.load_credentials("nobody")


def test_token_refresh_is_persisted(tmp_path, monkeypatch):
    from google.oauth2.credentials import Credentials

    store = FileTokenStore(tmp_path)
    store.save("c1", json.dumps({"token": "old", "refresh_token": "r", "client_id": "id", "client_secret": "s",
                                 "token_uri": "https://oauth2.googleapis.com/token", "expiry": "2000-01-01T00:00:00Z"}))

    def fake_refresh(self, request):
        self.token = "new-token"
        from datetime import timedelta
        self.expiry = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(hours=1)

    monkeypatch.setattr(Credentials, "refresh", fake_refresh)
    creds = OAuthManager(tmp_path / "cs.json", store).load_credentials("c1")
    assert creds.token == "new-token"
    assert json.loads(store.load("c1"))["token"] == "new-token"


def test_channel_identity_mismatch(ctx, fake_yt):
    with ctx.db.session() as s:
        ch = ChannelService(s).require("beyond-your-screen")
        ch.youtube_channel_id = "UC" + "z" * 22
    client = YouTubeClient(fake_yt, ctx.quota)
    with pytest.raises(ChannelMismatchError):
        ctx.verify_channel_identity(ch, client)


# -------------------------------------------------------------- discovery
def test_discovery_stores_and_dedupes(ctx):
    engine = DiscoveryEngine(ctx.db, ctx.discovery_client)
    r1 = engine.run_channel("beyond-your-screen")
    assert r1.keywords_searched >= 2
    assert r1.videos_new == 4  # A1, A2, A4 (near-dup of A1), A3
    assert r1.duplicates_flagged == 1
    r2 = engine.run_channel("beyond-your-screen")
    assert r2.videos_new == 0   # nothing stored twice
    with ctx.db.session() as s:
        rows = s.scalars(select(DiscoveredVideo)).all()
        assert len(rows) == 4
        assert all(r.channel_id and r.campaign_id for r in rows)
        dup = next(r for r in rows if r.video_id == "AAAAAAAAAA4")
        assert dup.status == "duplicate" and dup.duplicate_of_id is not None
        a1 = next(r for r in rows if r.video_id == "AAAAAAAAAA1")
        assert a1.url == "https://www.youtube.com/watch?v=AAAAAAAAAA1"
        assert a1.yt_channel_id.startswith("UC") and a1.published_at is not None
        runs = s.scalars(select(DiscoveryRun)).all()
        assert len(runs) == 2 and runs[0].status == "success"


def test_same_video_can_belong_to_two_channels(ctx, fake_yt):
    fake_yt.search_map["Indian traditions explained"] = ["AAAAAAAAAA1"]
    engine = DiscoveryEngine(ctx.db, ctx.discovery_client)
    engine.run_channel("beyond-your-screen")
    engine.run_channel("culture-of-india")
    with ctx.db.session() as s:
        n = s.scalar(select(func.count()).select_from(DiscoveredVideo).where(DiscoveredVideo.video_id == "AAAAAAAAAA1"))
        assert n == 2


def test_unique_constraint_blocks_duplicates(ctx):
    with ctx.db.session() as s:
        ch = ChannelService(s).require("beyond-your-screen")
        camp = ch.campaigns[0]
        s.add(DiscoveredVideo(channel_id=ch.id, campaign_id=camp.id, video_id="ZZZZZZZZZZ1", title="t", url="u"))
    with pytest.raises(IntegrityError):
        with ctx.db.session() as s:
            ch = ChannelService(s).require("beyond-your-screen")
            s.add(DiscoveredVideo(channel_id=ch.id, campaign_id=ch.campaigns[0].id, video_id="ZZZZZZZZZZ1", title="t", url="u"))


def test_discovery_partial_on_quota(ctx, fake_yt):
    engine = DiscoveryEngine(ctx.db, ctx.discovery_client)
    fake_yt.fail_next("search.list", http_error(403, "quotaExceeded"))
    r = engine.run_channel("beyond-your-screen")
    assert r.status == "failed" and r.errors


def test_adhoc_keyword_search_creates_keyword(ctx):
    engine = DiscoveryEngine(ctx.db, ctx.discovery_client)
    with ctx.db.session() as s:
        camp_id = ChannelService(s).require("culture-of-india").campaigns[0].id
    r = engine.search_keyword("culture-of-india", camp_id, "Diwali history and meaning", limit=5)
    assert r.videos_new == 1
    with ctx.db.session() as s:
        assert s.scalar(select(Keyword).where(Keyword.term == "Diwali history and meaning")) is not None


def test_discovery_respects_search_limit(ctx, fake_yt):
    engine = DiscoveryEngine(ctx.db, ctx.discovery_client)
    engine.run_channel("beyond-your-screen")
    search_calls = [p for op, p in fake_yt.calls if op == "search.list"]
    assert all(p["maxResults"] <= 25 for p in search_calls)
    assert all("publishedAfter" in p for p in search_calls)
