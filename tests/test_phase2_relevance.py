"""Phase 2: relevance engine, duplicate detection, channel-specific classification."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from ytga.db.models import DiscoveredVideo, RelevanceScore
from ytga.discovery.dedupe import normalise_title, text_similarity, title_fingerprint
from ytga.discovery.engine import DiscoveryEngine
from ytga.relevance.engine import (
    DISCARD,
    HIGH,
    REVIEW,
    ChannelProfile,
    RelevanceEngine,
    RelevanceScorer,
    VideoInput,
    classify,
)
from ytga.relevance.text import find_terms, stem, tokens

NOW = datetime.now(timezone.utc).replace(tzinfo=None)

TECH = ChannelProfile(
    slug="tech", topics=["artificial intelligence", "automation", "software development"],
    concepts={"artificial intelligence": ["ai", "machine learning", "llm", "neural network"],
              "automation": ["automate", "workflow", "no-code"],
              "software development": ["python", "programming", "developer"]},
    description="Technology analysis: AI, software and automation.", keywords=["AI agents explained"],
    languages=["en"], signal_terms=["explained", "tutorial"], negative_keywords=["prank"],
)
CULTURE = ChannelProfile(
    slug="culture", topics=["indian festivals", "indian heritage"],
    concepts={"indian festivals": ["diwali", "holi", "festival"], "indian heritage": ["temple", "heritage", "unesco"]},
    description="Indian festivals and heritage.", languages=["en", "hi"], signal_terms=["documentary", "explained"],
)


def score(profile, others, title, desc="", days=3, kw=None, **kw2):
    return RelevanceScorer(profile, others).score(
        VideoInput(title=title, description=desc, published_at=NOW - timedelta(days=days), **kw2),
        keyword=kw, max_age_days=180, now=NOW)


# ------------------------------------------------------------- text utils
def test_stemming_and_phrases():
    assert stem("festivals") == stem("festival")
    assert stem("automating") == "automat"
    assert find_terms("Intro to Machine Learning for devs", ["machine learning", "ai"]) == ["machine learning"]
    assert "the" not in tokens("the AI")


def test_classification_thresholds():
    assert classify(80) == HIGH and classify(79.9) == REVIEW and classify(60) == REVIEW and classify(59.9) == DISCARD


# ---------------------------------------------------------------- scoring
def test_weights_and_bounds():
    b = score(TECH, [CULTURE], "AI agents explained: LLM workflow automation in Python",
              "A tutorial on machine learning, llm agents and workflow automation for every developer.",
              kw="AI agents explained", default_audio_language="en")
    assert 0 <= b.topic <= 40 and 0 <= b.title <= 20 and 0 <= b.description <= 15
    assert 0 <= b.audience <= 15 and 0 <= b.freshness <= 10
    assert b.total == pytest.approx(b.topic + b.title + b.description + b.audience + b.freshness, abs=0.2)
    assert b.classification == HIGH


def test_semantic_signal_not_just_keywords():
    # No search keyword in title, yet strongly on-topic through concept vocabulary + profile similarity
    b = score(TECH, [CULTURE], "Neural network basics for Python programmers",
              "Machine learning fundamentals and how a neural network learns.", kw="AI agents explained")
    assert b.topic > 25 and b.total >= 60


def test_off_topic_is_discarded():
    b = score(TECH, [CULTURE], "My morning routine vlog", "day in my life")
    assert b.classification == DISCARD and b.topic == 0


def test_channel_specific_classification():
    title, desc = "Diwali festival explained", "Documentary on the Diwali festival and temple heritage traditions."
    for_culture = score(CULTURE, [TECH], title, desc)
    for_tech = score(TECH, [CULTURE], title, desc)
    assert for_culture.classification == HIGH
    assert for_tech.classification == DISCARD


def test_negative_keywords_force_discard():
    b = score(TECH, [], "AI prank on my friends with an llm", "ai machine learning prank")
    assert b.total <= 40 and b.classification == DISCARD
    assert any("negative" in f for f in b.rationale["flags"])


def test_language_and_kids_affect_audience():
    en = score(TECH, [], "AI explained", "machine learning", default_audio_language="en")
    de = score(TECH, [], "AI explained", "machine learning", default_audio_language="de")
    kids = score(TECH, [], "AI explained", "machine learning", made_for_kids=True)
    assert en.audience > de.audience
    assert kids.audience == 0


def test_freshness_decay():
    fresh = score(TECH, [], "AI explained", days=1)
    mid = score(TECH, [], "AI explained", days=90)
    old = score(TECH, [], "AI explained", days=400)
    assert fresh.freshness == 10 and 0 < mid.freshness < 10 and old.freshness == 0


def test_clickbait_penalised():
    calm = score(TECH, [], "AI agents explained", "llm")
    loud = score(TECH, [], "AI AGENTS WILL DESTROY EVERYTHING!!!", "llm")
    assert loud.audience < calm.audience


# --------------------------------------------------------------- dedupe
def test_title_fingerprint_near_duplicates():
    a = "AI agents explained: how LLM tool use works"
    b = "AI Agents Explained - How LLM Tool Use Works (Re-upload) #shorts"
    assert title_fingerprint(a) == title_fingerprint(b)
    assert title_fingerprint("Diwali explained") != title_fingerprint(a)
    assert normalise_title("Part 2: Holi 2026!!") == "holi"


def test_text_similarity():
    assert text_similarity("the quick brown fox jumps", "the quick brown fox jumps") == 1.0
    assert text_similarity("the quick brown fox jumps", "an entirely different sentence here") == 0.0


# --------------------------------------------------------------- engine
def test_engine_persists_scores_and_status(ctx):
    DiscoveryEngine(ctx.db, ctx.discovery_client).run_channel("beyond-your-screen")
    counts = RelevanceEngine(ctx.db).score_channel("beyond-your-screen")
    assert counts["duplicate"] == 1
    with ctx.db.session() as s:
        rows = {v.video_id: v for v in s.scalars(select(DiscoveredVideo))}
        assert rows["AAAAAAAAAA1"].score.classification == HIGH
        assert rows["AAAAAAAAAA1"].status == "scored"
        assert rows["AAAAAAAAAA2"].score.classification == DISCARD
        assert rows["AAAAAAAAAA2"].status == "discarded"
        assert rows["AAAAAAAAAA4"].score.classification == DISCARD  # near duplicate
        sc = rows["AAAAAAAAAA1"].score
        assert sc.channel_id == rows["AAAAAAAAAA1"].channel_id and sc.campaign_id
        assert "matched_topics" in sc.rationale


def test_engine_does_not_rescore_by_default(ctx):
    DiscoveryEngine(ctx.db, ctx.discovery_client).run_channel("beyond-your-screen")
    eng = RelevanceEngine(ctx.db)
    eng.score_channel("beyond-your-screen")
    assert sum(eng.score_channel("beyond-your-screen").values()) == 0
    assert sum(eng.score_channel("beyond-your-screen", rescore=True).values()) == 4
    with ctx.db.session() as s:
        assert len(s.scalars(select(RelevanceScore)).all()) == 4  # updated in place, unique per video
