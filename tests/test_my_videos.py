"""'My videos' library, matching, link suggestions with limits, review & publishing."""
from __future__ import annotations

import sqlite3
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from fakes import make_video
from ytga.db.models import Channel, CommentDraft, DiscoveredVideo, OwnVideo
from ytga.db.session import Database
from ytga.promotion.library import default_summary, parse_video_id
from ytga.promotion.linker import match_videos
from ytga.scheduler import run_pipeline
from ytga.workflow.review import ReviewError

OUR_COI = "UC" + "c" * 22


@pytest.fixture
def app(ctx, fake_yt):
    ctx.__dict__["oauth"] = SimpleNamespace(load_credentials=lambda slug: object(), has_token=lambda slug: True)
    fake_yt.my_channel["id"] = OUR_COI
    # our own uploads on Culture of India
    ours = [
        make_video("OWNVIDEO001", "Diwali traditions across India",
                   "How Diwali is celebrated in different regions: Lakshmi puja, rangoli and the story of Rama. https://x.y #diwali",
                   channel_id=OUR_COI, channel_title="Culture of India", tags=["diwali", "festival"]),
        make_video("OWNVIDEO002", "Konark Sun Temple: architecture explained",
                   "A documentary on the heritage and temple architecture of Konark.", channel_id=OUR_COI,
                   channel_title="Culture of India"),
        make_video("OWNVIDEO003", "Street food of Kolkata", "Snacks and sweets.", channel_id=OUR_COI),
    ]
    for v in ours:
        fake_yt.videos_db[v["id"]] = v
    fake_yt.channels_db[OUR_COI] = {"id": OUR_COI, "snippet": {"title": "Culture of India"}, "statistics": {},
                                    "contentDetails": {"relatedPlaylists": {"uploads": "UU" + "c" * 22}}}
    fake_yt.uploads["UU" + "c" * 22] = [v["id"] for v in ours]
    # more discovered Diwali videos from different creators
    for i, cid in enumerate("defgh"):
        vid = f"DIWALI0000{i}"
        fake_yt.videos_db[vid] = make_video(vid, f"Diwali celebration and meaning explained part {i}",
                                            "The significance of Diwali, Lakshmi puja, rangoli and Rama's return.",
                                            channel_id="UC" + cid * 22, channel_title=f"Creator {cid}")
    fake_yt.search_map["Diwali history and meaning"] = ["BBBBBBBBBB1"] + [f"DIWALI0000{i}" for i in range(5)]
    with ctx.db.session() as s:
        ch = s.scalar(select(Channel).where(Channel.slug == "culture-of-india"))
        ch.youtube_channel_id, ch.allow_links = OUR_COI, True
    return ctx


def drafts(app, slug="culture-of-india"):
    with app.db.session() as s:
        ch = s.scalar(select(Channel).where(Channel.slug == slug))
        return list(s.scalars(select(CommentDraft).where(CommentDraft.channel_id == ch.id)))


# ----------------------------------------------------------------- library
@pytest.mark.parametrize("raw", ["OWNVIDEO001", "https://www.youtube.com/watch?v=OWNVIDEO001&t=5",
                                 "https://youtu.be/OWNVIDEO001?si=abc", "youtube.com/shorts/OWNVIDEO001",
                                 "https://m.youtube.com/watch?v=OWNVIDEO001"])
def test_parse_video_id(raw):
    assert parse_video_id(raw) == "OWNVIDEO001"


def test_parse_video_id_rejects_junk():
    with pytest.raises(ValueError):
        parse_video_id("https://example.com/watch?v=OWNVIDEO001")


def test_sync_uploads_and_keep_edited_summary(app):
    lib = app.own_videos()
    assert lib.sync_uploads("culture-of-india") == {"added": 3, "updated": 0}
    vids = {v.video_id: v for v in lib.list("culture-of-india")}
    assert "http" not in vids["OWNVIDEO001"].summary and "#" not in vids["OWNVIDEO001"].summary
    lib.update("culture-of-india", "OWNVIDEO001", summary="Regional Diwali customs, from rangoli to Lakshmi puja")
    assert lib.sync_uploads("culture-of-india") == {"added": 0, "updated": 3}
    v1 = next(v for v in lib.list("culture-of-india") if v.video_id == "OWNVIDEO001")
    assert v1.summary == "Regional Diwali customs, from rangoli to Lakshmi puja"


def test_sync_requires_channel_id(app):
    with app.db.session() as s:
        s.scalar(select(Channel).where(Channel.slug == "culture-of-india")).youtube_channel_id = None
    with pytest.raises(ValueError, match="auth"):
        app.own_videos().sync_uploads("culture-of-india")


def test_add_by_url_only_own_videos(app):
    lib = app.own_videos()
    ov = lib.add("culture-of-india", "https://youtu.be/OWNVIDEO002", summary="Konark's sun temple design")
    assert ov.summary == "Konark's sun temple design"
    with pytest.raises(ValueError, match="another channel"):
        lib.add("culture-of-india", "https://www.youtube.com/watch?v=BBBBBBBBBB1")
    with pytest.raises(ValueError, match="link"):
        lib.update("culture-of-india", "OWNVIDEO002", summary="see https://spam")


def test_default_summary_strips_links():
    d = SimpleNamespace(title="T", description="Short.")
    assert default_summary(d) == "T"


# ---------------------------------------------------------------- matching
def test_matching_requires_shared_topic(app):
    app.own_videos().sync_uploads("culture-of-india")
    run_pipeline(app, ["culture-of-india"])
    with app.db.session() as s:
        ch = s.scalar(select(Channel).where(Channel.slug == "culture-of-india"))
        own = list(s.scalars(select(OwnVideo).where(OwnVideo.channel_id == ch.id)))
        diwali = s.scalar(select(DiscoveredVideo).where(DiscoveredVideo.video_id == "BBBBBBBBBB1"))
        temple = s.scalar(select(DiscoveredVideo).where(DiscoveredVideo.video_id == "BBBBBBBBBB2"))
        from ytga.relevance.engine import ChannelProfile
        vocab = ChannelProfile.from_channel(ch, []).all_terms
        m_diwali = match_videos(diwali, own, vocab)
        m_temple = match_videos(temple, own, vocab)
        titles = {o.id: o.title for o in own}
    assert titles[m_diwali[0].own_video_id] == "Diwali traditions across India"
    assert titles[m_temple[0].own_video_id].startswith("Konark")
    assert all(titles[m.own_video_id] != "Street food of Kolkata" for m in m_diwali + m_temple)


# ---------------------------------------------------------- suggestions/limits
def test_links_suggested_within_share_and_rules(app):
    app.own_videos().sync_uploads("culture-of-india")
    rep = run_pipeline(app, ["culture-of-india"])
    ds = drafts(app)
    linked = [d for d in ds if d.own_video_id]
    assert rep.channels["culture-of-india"]["drafts"]["own_video_links"] == len(linked) >= 1
    assert len(linked) <= max(1, int(0.2 * len(ds)))
    for d in linked:
        assert d.resource_url.startswith("https://www.youtube.com/watch?v=OWNVIDEO")
        assert "our channel" in d.resource_note and "http" not in d.resource_note
        assert "http" not in d.suggested_text            # the comment body itself never carries the link
    with app.db.session() as s:   # never comment on our own uploads
        own_ids = {"OWNVIDEO001", "OWNVIDEO002", "OWNVIDEO003"}
        assert not any(s.get(DiscoveredVideo, d.discovered_video_id).video_id in own_ids for d in ds)


def test_no_links_when_channel_disallows(app):
    with app.db.session() as s:
        s.scalar(select(Channel).where(Channel.slug == "culture-of-india")).allow_links = False
    app.own_videos().sync_uploads("culture-of-india")
    run_pipeline(app, ["culture-of-india"])
    assert not any(d.own_video_id for d in drafts(app))


def test_weekly_cap_per_own_video(app):
    app.settings = app.settings.__class__(**{**app.settings.__dict__, "max_link_share": 1.0,
                                             "max_links_per_own_video_per_week": 2})
    app.own_videos().sync_uploads("culture-of-india")
    run_pipeline(app, ["culture-of-india"])
    counts = {}
    for d in drafts(app):
        if d.own_video_id:
            counts[d.own_video_id] = counts.get(d.own_video_id, 0) + 1
    assert counts and max(counts.values()) <= 2


def test_manual_choice_and_removal(app):
    app.own_videos().sync_uploads("culture-of-india")
    run_pipeline(app, ["culture-of-india"])
    rs = app.review()
    d = next(d for d in drafts(app) if d.own_video_id)
    rs.set_own_video(d.id, None)
    assert next(x for x in drafts(app) if x.id == d.id).resource_url is None
    with app.db.session() as s:
        food = s.scalar(select(OwnVideo).where(OwnVideo.video_id == "OWNVIDEO003"))
    with pytest.raises(ReviewError, match="can't be linked"):
        rs.set_own_video(d.id, food.id)                     # unrelated video is refused
    rs.set_own_video(d.id, d.own_video_id, note="Our video looks at how this differs by region")
    x = next(x for x in drafts(app) if x.id == d.id)
    assert x.resource_note == "Our video looks at how this differs by region"
    rs.set_resource_note(d.id, "Subscribe now for more!")
    with pytest.raises(ReviewError, match="promotional"):
        rs.approve(d.id)


# ------------------------------------------------------------------ publishing
def test_show_example(app, capsys):
    app.own_videos().sync_uploads("culture-of-india")
    run_pipeline(app, ["culture-of-india"])
    from ytga.workflow.publisher import compose_text
    d = next(d for d in drafts(app) if d.own_video_id)
    print("\n----\n" + compose_text(d, True) + "\n----")


def test_publish_appends_note_and_link_and_limits_share(app, fake_yt):
    app.own_videos().sync_uploads("culture-of-india")
    run_pipeline(app, ["culture-of-india"])
    linked = [d for d in drafts(app) if d.own_video_id]
    plain = [d for d in drafts(app) if not d.own_video_id]
    rs, pub = app.review(), app.publisher()
    rs.approve(linked[0].id)
    assert pub.publish(linked[0].id).ok
    text = fake_yt.inserted[-1]["snippet"]["topLevelComment"]["snippet"]["textOriginal"]
    body, note, url = text.split("\n\n")[0], text.split("\n\n")[1].split("\n")[0], text.split("\n")[-1]
    assert "our channel" in note and url.startswith("https://www.youtube.com/watch?v=OWNVIDEO")
    assert "http" not in body
    # a second link right away exceeds the 20 % share → blocked until more plain comments are posted
    with app.db.session() as s:
        d2 = s.get(CommentDraft, plain[0].id)
        ov = s.scalar(select(OwnVideo).where(OwnVideo.video_id == "OWNVIDEO002"))
        d2.resource_url, d2.own_video_id, d2.resource_note = ov.url, ov.id, "Related"
    rs.approve(plain[0].id)
    assert any("link limit" in p for p in pub.preflight(plain[0].id))


# ------------------------------------------------------------------ migration
def test_existing_database_gets_new_columns(tmp_path):
    path = tmp_path / "old.db"
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE comment_drafts (id INTEGER PRIMARY KEY, discovered_video_id INT, channel_id INT, "
                "campaign_id INT, suggested_text TEXT, edited_text TEXT, resource_url TEXT, source TEXT, "
                "template_id TEXT, grounding JSON, status TEXT, created_at DATETIME, updated_at DATETIME)")
    con.commit()
    con.close()
    Database(f"sqlite:///{path.as_posix()}")
    cols = {r[1] for r in sqlite3.connect(path).execute("PRAGMA table_info(comment_drafts)")}
    assert {"own_video_id", "resource_note"} <= cols
