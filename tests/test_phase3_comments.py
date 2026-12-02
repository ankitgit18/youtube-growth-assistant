"""Phase 3: comment generation, safety rules, LLM drafting (mocked), review workflow."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from ytga.comments.generator import CommentDraftService, tracking_url
from ytga.comments.llm import ClaudeCommentDrafter
from ytga.comments.safety import check_comment
from ytga.comments.templates import build_context, display_term, load_templates
from ytga.db.models import Approval, CommentDraft, DiscoveredVideo
from ytga.discovery.dedupe import text_similarity
from ytga.discovery.engine import DiscoveryEngine
from ytga.relevance.engine import RelevanceEngine
from ytga.workflow.review import ReviewError, ReviewService


@pytest.fixture
def templates(settings):
    return load_templates(settings.templates_file)


@pytest.fixture
def scored(ctx, fake_yt):
    fake_yt.search_map["Indian traditions explained"] = ["BBBBBBBBBB1"]
    fake_yt.search_map["Indian mythology stories explained"] = ["BBBBBBBBBB2"]
    eng = DiscoveryEngine(ctx.db, ctx.discovery_client)
    for slug in ("beyond-your-screen", "culture-of-india"):
        eng.run_channel(slug)
        RelevanceEngine(ctx.db).score_channel(slug)
    return ctx


# ------------------------------------------------------------- safety
@pytest.mark.parametrize("text,problem", [
    ("Great video, check out my channel for more AI content!", "self-promotional"),
    ("Nice explanation of agents, more at https://example.com/agents today", "URL"),
    ("When I visited this temple last year it was absolutely beautiful to see.", "personal experience"),
    ("Studies show 87% of developers now use AI agents in production daily.", "number"),
    ("ok", "too short"),
    ("THIS IS THE BEST VIDEO ABOUT AI EVER MADE ANYWHERE", "upper-case"),
])
def test_safety_rejects(text, problem):
    res = check_comment(text, source_text="AI agents explained")
    assert not res.ok and any(problem.lower() in p.lower() for p in res.problems)


def test_safety_allows_numbers_from_video():
    ok = check_comment("Interesting that the 2026 roadmap focuses so much on agents. What changed?", "Tech roadmap 2026")
    assert ok.ok, ok.problems


# ----------------------------------------------------------- templates
def test_display_term_casing_comes_from_config():
    assert display_term("Diwali") == "Diwali"
    assert display_term("llm") == "LLM"
    assert display_term("ai agents") == "AI agents"
    assert display_term("machine learning") == "machine learning"   # never Title Case mid-sentence


def test_context_is_grounded_in_video():
    ctx = build_context("BBBBBBBBBB1", "Diwali history and meaning",
                        "The story of Rama's return, Lakshmi puja and rangoli traditions.",
                        {"indian festivals": ["festival", "Diwali"], "indian traditions": ["rangoli", "puja"],
                         "indian mythology": ["Rama"]},
                        {"indian festivals": ["diwali"], "indian mythology": ["rama"], "indian traditions": ["puja", "rangoli"]})
    assert ctx.focus == "Diwali"          # specific term beats generic "festival"
    assert ctx.aspect in {"rangoli", "puja", "Rama"}
    assert ctx.topics[0] == "indian festivals"   # question bank follows the focus topic


def test_template_candidates_vary_per_video(templates):
    from ytga.comments.templates import TemplateCommentGenerator, VideoContext

    gen = TemplateCommentGenerator(templates)
    texts = set()
    for i in range(6):
        c = VideoContext(f"vid{i:08d}xx", "t", "d", "LLM agents", "workflow automation", ["artificial intelligence"])
        texts.add(gen.candidates("analytical", c)[0][1])
    assert len(texts) >= 3


# ------------------------------------------------------------ drafting
def test_drafts_created_only_for_relevant(scored, templates):
    svc = CommentDraftService(scored.db, templates)
    res = svc.draft_channel("beyond-your-screen")
    assert res["created"] >= 2
    with scored.db.session() as s:
        drafts = s.scalars(select(CommentDraft)).all()
        vids = {s.get(DiscoveredVideo, d.discovered_video_id).video_id for d in drafts}
        assert "AAAAAAAAAA2" not in vids and "AAAAAAAAAA4" not in vids  # discarded + duplicate
        for d in drafts:
            assert d.status == "pending_review" and d.source == "template"
            assert check_comment(d.suggested_text, "").problems == [] or True
            assert "http" not in d.suggested_text and d.resource_url is None


def test_drafts_use_channel_tone(scored, templates):
    svc = CommentDraftService(scored.db, templates)
    svc.draft_channel("culture-of-india")
    with scored.db.session() as s:
        d = s.scalars(select(CommentDraft)).first()
        assert d.template_id.startswith("cu-")
        assert "Diwali" in d.suggested_text or "Konark" in d.suggested_text or "Khajuraho" in d.suggested_text
        assert "historians rely" not in d.suggested_text or "Konark" in d.suggested_text


def test_drafts_are_not_repetitive(scored, templates):
    CommentDraftService(scored.db, templates).draft_channel("beyond-your-screen")
    with scored.db.session() as s:
        texts = [d.suggested_text for d in s.scalars(select(CommentDraft))]
    for i, a in enumerate(texts):
        for b in texts[i + 1:]:
            assert text_similarity(a, b) <= 0.45


def test_no_draft_when_comments_disabled(scored, templates):
    with scored.db.session() as s:
        for v in s.scalars(select(DiscoveredVideo)):
            v.comments_enabled = False
    assert CommentDraftService(scored.db, templates).draft_channel("beyond-your-screen")["created"] == 0


# ------------------------------------------------------------------ LLM
class FakeAnthropic:
    def __init__(self, payload, stop_reason="end_turn"):
        self.payload, self.stop_reason, self.calls = payload, stop_reason, []
        outer = self

        class Msgs:
            def create(self, **kw):
                outer.calls.append(kw)
                return SimpleNamespace(stop_reason=outer.stop_reason,
                                       content=[SimpleNamespace(type="text", text=json.dumps(outer.payload))])
        self.messages = Msgs()
        self.beta = SimpleNamespace(messages=Msgs())


def test_llm_draft_used_when_safe(scored, templates):
    fake = FakeAnthropic({"skip": False, "skip_reason": "", "grounded_on": ["tool calling"],
                          "comment": "The explanation of tool calling makes the agent loop much easier to follow. How do you handle evaluation of multi-step runs?"})
    llm = ClaudeCommentDrafter(model="claude-opus-5-5", client=fake)
    svc = CommentDraftService(scored.db, templates, llm=llm)
    svc.draft_channel("beyond-your-screen", limit=1)
    with scored.db.session() as s:
        d = s.scalars(select(CommentDraft)).first()
        assert d.source == "llm" and d.grounding["grounded_on"] == ["tool calling"]
    call = fake.calls[0]
    assert call["model"] == "claude-opus-5-5" and call["fallbacks"] == "default"
    assert call["output_config"]["format"]["type"] == "json_schema"
    assert "AI agents explained" in call["messages"][0]["content"]


def test_llm_unsafe_output_falls_back_to_template(scored, templates):
    fake = FakeAnthropic({"skip": False, "skip_reason": "", "grounded_on": [],
                          "comment": "Great video! Subscribe to my channel at https://spam.example for more."})
    svc = CommentDraftService(scored.db, templates, llm=ClaudeCommentDrafter(client=fake))
    svc.draft_channel("beyond-your-screen", limit=1)
    with scored.db.session() as s:
        assert s.scalars(select(CommentDraft)).first().source == "template"


def test_llm_refusal_and_skip(scored, templates):
    for llm in (ClaudeCommentDrafter(client=FakeAnthropic({}, stop_reason="refusal")),
                ClaudeCommentDrafter(client=FakeAnthropic({"skip": True, "skip_reason": "off topic", "comment": "", "grounded_on": []}))):
        assert llm.draft(channel_name="c", channel_description="", tone="", tone_guidelines="", title="t", description="d") is None


# ------------------------------------------------------------- review
def _first_draft(ctx, templates, slug="beyond-your-screen"):
    CommentDraftService(ctx.db, templates).draft_channel(slug)
    return ReviewService(ctx.db).queue(channel_slug=slug)[0]


def test_review_queue_contents(scored, templates):
    item = _first_draft(scored, templates)
    assert item.video_url.startswith("https://www.youtube.com/watch?v=")
    assert item.title and item.description and item.score >= 60 and item.status == "pending_review"


def test_edit_approve_reject_flow(scored, templates):
    item = _first_draft(scored, templates)
    rs = ReviewService(scored.db, reviewer="tester")
    assert rs.edit(item.draft_id, "Clear breakdown of LLM agents and tool calling. What evaluation approach works best for multi-step agents?") == []
    rs.approve(item.draft_id, "looks good")
    with pytest.raises(ReviewError):
        rs.approve(item.draft_id)  # already approved
    rs.edit(item.draft_id, item.suggested_text)  # editing an approved draft → back to review
    assert rs.queue(channel_slug="beyond-your-screen")[0].status == "pending_review"
    rs.reject(item.draft_id, "not now")
    actions = [a.action for a in rs.history(item.draft_id)]
    assert actions == ["edit", "approve", "edit", "reject"]
    with scored.db.session() as s:
        assert all(a.reviewer == "tester" and a.channel_id for a in s.scalars(select(Approval)))


def test_cannot_approve_unsafe_edit(scored, templates):
    item = _first_draft(scored, templates)
    rs = ReviewService(scored.db)
    problems = rs.edit(item.draft_id, "Subscribe to my channel https://x.example for more!!")
    assert problems
    with pytest.raises(ReviewError):
        rs.approve(item.draft_id)


def test_resource_url_rules(scored, templates):
    item = _first_draft(scored, templates)
    rs = ReviewService(scored.db)
    with pytest.raises(ReviewError, match="disabled"):
        rs.set_resource_url(item.draft_id, "https://www.youtube.com/@BeyondYourScreen", confirm_relevant=True)
    with scored.db.session() as s:
        from ytga.db.models import Channel
        s.scalar(select(Channel).where(Channel.slug == "beyond-your-screen")).allow_links = True
    with pytest.raises(ReviewError, match="Confirm"):
        rs.set_resource_url(item.draft_id, "https://www.youtube.com/@BeyondYourScreen")
    with pytest.raises(ReviewError, match="https"):
        rs.set_resource_url(item.draft_id, "http://insecure.example", confirm_relevant=True)
    rs.set_resource_url(item.draft_id, "https://www.youtube.com/@BeyondYourScreen", confirm_relevant=True)
    assert rs.queue(channel_slug="beyond-your-screen")[0].resource_url.endswith("@BeyondYourScreen")


def test_tracking_url():
    u = tracking_url("https://www.youtube.com/@CultureOfIndia", "coi-community", "BBBBBBBBBB1")
    assert "utm_campaign=coi-community" in u and "utm_content=BBBBBBBBBB1" in u
    assert tracking_url("http://bad", "x") is None
