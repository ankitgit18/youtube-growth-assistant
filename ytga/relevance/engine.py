"""Channel-specific relevance scoring.

Score components (max points):
    topic relevance        40  concept coverage across channel topics + TF-IDF similarity to the channel
                               profile, with a contrast check against the other configured channels
    title relevance        20  concept vocabulary and search-keyword coverage in the title
    description relevance  15  concept density and profile similarity of the description
    audience alignment     15  language match, audience signal terms, quality / clickbait checks,
                               negative keywords and made-for-kids exclusion
    content freshness      10  linear decay over the campaign's max age window

Classification: >= 80 highly_relevant, 60-79 needs_review, < 60 discard.
"""
from __future__ import annotations

import logging
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone

from sqlalchemy import select

from ..db.models import Campaign, Channel, DiscoveredVideo, Keyword, RelevanceScore, utcnow
from ..db.session import Database
from .text import (
    TfidfModel,
    caps_ratio,
    find_terms,
    has_devanagari,
    tokens,
)

log = logging.getLogger(__name__)

ENGINE_VERSION = "2.0"
HIGH = "highly_relevant"
REVIEW = "needs_review"
DISCARD = "discard"


def classify(total: float, high: float = 80, review: float = 60) -> str:
    if total >= high:
        return HIGH
    if total >= review:
        return REVIEW
    return DISCARD


@dataclass
class ChannelProfile:
    slug: str
    topics: list[str]
    concepts: dict[str, list[str]]
    description: str = ""
    keywords: list[str] = field(default_factory=list)
    languages: list[str] = field(default_factory=lambda: ["en"])
    signal_terms: list[str] = field(default_factory=list)
    negative_keywords: list[str] = field(default_factory=list)

    @classmethod
    def from_channel(cls, ch: Channel, keywords: list[str]) -> "ChannelProfile":
        aud = ch.audience or {}
        return cls(
            slug=ch.slug, topics=list(ch.topics or []), concepts=dict(ch.concepts or {}),
            description=ch.description or "", keywords=keywords,
            languages=[l.lower() for l in aud.get("languages", ["en"])],
            signal_terms=list(aud.get("signal_terms", [])), negative_keywords=list(ch.negative_keywords or []),
        )

    def topic_terms(self, topic: str) -> list[str]:
        return [topic] + list(self.concepts.get(topic, []))

    @property
    def all_terms(self) -> list[str]:
        seen, out = set(), []
        for t in self.topics:
            for term in self.topic_terms(t):
                if term.lower() not in seen:
                    seen.add(term.lower())
                    out.append(term)
        return out

    def profile_tokens(self) -> list[str]:
        text = " ".join([self.description, " ".join(self.topics), " ".join(self.all_terms), " ".join(self.keywords)])
        return tokens(text)


@dataclass
class VideoInput:
    title: str
    description: str = ""
    tags: list[str] = field(default_factory=list)
    published_at: datetime | None = None
    default_language: str | None = None
    default_audio_language: str | None = None
    made_for_kids: bool = False
    comments_enabled: bool = True

    @property
    def full_text(self) -> str:
        return f"{self.title} {self.title} {' '.join(self.tags)} {self.description}"

    @property
    def language(self) -> str | None:
        lang = self.default_audio_language or self.default_language
        return lang.split("-")[0].lower() if lang else None


@dataclass
class ScoreBreakdown:
    topic: float
    title: float
    description: float
    audience: float
    freshness: float
    total: float
    classification: str
    rationale: dict


def _clamp(x: float, lo: float = 0.0, hi: float = 1.0) -> float:
    return max(lo, min(hi, x))


class RelevanceScorer:
    """Pure scoring logic (no database) — easy to unit test and tune."""

    SIM_FULL = 0.22        # cosine similarity that earns full semantic credit
    DESC_SIM_FULL = 0.18

    def __init__(self, profile: ChannelProfile, other_profiles: list[ChannelProfile] | None = None,
                 corpus: list[list[str]] | None = None, high: float = 80, review: float = 60):
        self.p = profile
        self.others = other_profiles or []
        docs = [profile.profile_tokens()] + [o.profile_tokens() for o in self.others] + list(corpus or [])
        self.tfidf = TfidfModel(docs)
        self.profile_vec = self.tfidf.vector(profile.profile_tokens())
        self.other_vecs = {o.slug: self.tfidf.vector(o.profile_tokens()) for o in self.others}
        self.high, self.review = high, review

    def score(self, v: VideoInput, keyword: str | None = None, max_age_days: int = 180,
              now: datetime | None = None) -> ScoreBreakdown:
        r: dict = {}
        full = v.full_text
        vid_vec = self.tfidf.vector(tokens(full))

        # ---------------- topic (40)
        matched_topics = {t: find_terms(full, self.p.topic_terms(t)) for t in self.p.topics}
        matched_topics = {t: hits for t, hits in matched_topics.items() if hits}
        coverage = _clamp(len(matched_topics) / 2)
        sim = self.tfidf.cosine(self.profile_vec, vid_vec)
        sem = _clamp(sim / self.SIM_FULL)
        topic_raw = 0.55 * coverage + 0.45 * sem
        contrast = {slug: round(self.tfidf.cosine(vec, vid_vec), 3) for slug, vec in self.other_vecs.items()}
        best_other = max(contrast.values(), default=0.0)
        if best_other > sim * 1.5 and best_other > 0.08:
            topic_raw *= 0.6
            r["contrast_penalty"] = f"video is closer to another channel's profile ({best_other:.2f} vs {sim:.2f})"
        topic = 40 * _clamp(topic_raw)
        r["matched_topics"] = {t: hits[:5] for t, hits in matched_topics.items()}
        r["profile_similarity"] = round(sim, 3)
        if contrast:
            r["other_channel_similarity"] = contrast

        # ---------------- title (20)
        title_hits = find_terms(v.title, self.p.all_terms)
        kw_frac = 0.0
        if keyword:
            kw_tokens = set(tokens(keyword))
            if kw_tokens:
                kw_frac = len(kw_tokens & set(tokens(v.title))) / len(kw_tokens)
        title_concept = _clamp(len(title_hits) / 2)
        title = 20 * _clamp(0.6 * title_concept + 0.4 * max(kw_frac, title_concept * 0.5))
        r["title_terms"] = title_hits[:8]
        r["keyword_coverage"] = round(kw_frac, 2)

        # ---------------- description (15)
        desc = (v.description or "").strip()
        if desc:
            desc_hits = find_terms(desc, self.p.all_terms)
            dsim = self.tfidf.cosine(self.profile_vec, self.tfidf.vector(tokens(desc)))
            description = 15 * _clamp(0.6 * _clamp(len(desc_hits) / 4) + 0.4 * _clamp(dsim / self.DESC_SIM_FULL))
            r["description_terms"] = desc_hits[:8]
        else:
            description = 0.0
            r["description_terms"] = []

        # ---------------- audience (15)
        flags: list[str] = []
        lang = v.language
        if lang is None:
            lang_score = 0.7
            if has_devanagari(v.title):
                lang_score = 1.0 if "hi" in self.p.languages else 0.3
        else:
            lang_score = 1.0 if lang in self.p.languages else 0.15
            if lang_score < 1:
                flags.append(f"language '{lang}' not in channel audience {self.p.languages}")
        signals = find_terms(full, self.p.signal_terms)
        quality = 1.0
        if caps_ratio(v.title) > 0.6:
            quality -= 0.5
            flags.append("mostly upper-case title (clickbait signal)")
        if v.title.count("!") >= 3:
            quality -= 0.3
            flags.append("excessive exclamation marks")
        audience = 15 * _clamp(0.55 * lang_score + 0.3 * _clamp(len(signals)) + 0.15 * _clamp(quality))
        negatives = find_terms(full, self.p.negative_keywords)
        if negatives:
            audience = 0.0
            flags.append(f"negative keywords: {negatives}")
        if v.made_for_kids:
            audience = 0.0
            flags.append("made for kids (comments not available)")
        r["audience_signals"] = signals[:5]

        # ---------------- freshness (10)
        now = now or datetime.now(timezone.utc).replace(tzinfo=None)
        if v.published_at is None:
            freshness = 5.0
            age = None
        else:
            pub = v.published_at.replace(tzinfo=None) if v.published_at.tzinfo else v.published_at
            age = max(0.0, (now - pub).total_seconds() / 86400)
            window = max(8, max_age_days)
            freshness = 10.0 if age <= 7 else 10 * _clamp(1 - (age - 7) / (window - 7))
        r["age_days"] = None if age is None else round(age, 1)

        total = round(topic + title + description + audience + freshness, 1)
        if negatives:
            total = min(total, 40.0)          # never eligible
        if not v.comments_enabled:
            flags.append("comments disabled on this video")
        r["flags"] = flags
        return ScoreBreakdown(
            topic=round(topic, 1), title=round(title, 1), description=round(description, 1),
            audience=round(audience, 1), freshness=round(freshness, 1), total=total,
            classification=classify(total, self.high, self.review), rationale=r,
        )


class RelevanceEngine:
    """Scores stored videos for one channel and persists ``relevance_scores``."""

    def __init__(self, db: Database, high: float = 80, review: float = 60):
        self.db = db
        self.high, self.review = high, review

    def _profiles(self, s, channel: Channel) -> tuple[ChannelProfile, list[ChannelProfile]]:
        def kws(ch):
            return [k.term for k in s.scalars(select(Keyword).where(Keyword.channel_id == ch.id, Keyword.enabled.is_(True)))]

        own = ChannelProfile.from_channel(channel, kws(channel))
        others = [ChannelProfile.from_channel(o, kws(o)) for o in s.scalars(select(Channel).where(Channel.id != channel.id))]
        return own, others

    def score_channel(self, slug: str, rescore: bool = False, video_ids: list[int] | None = None) -> dict[str, int]:
        counts = {HIGH: 0, REVIEW: 0, DISCARD: 0, "duplicate": 0}
        with self.db.session() as s:
            channel = s.scalar(select(Channel).where(Channel.slug == slug))
            if channel is None:
                raise ValueError(f"Unknown channel {slug}")
            q = select(DiscoveredVideo).where(DiscoveredVideo.channel_id == channel.id)
            if video_ids:
                q = q.where(DiscoveredVideo.id.in_(video_ids))
            elif not rescore:
                q = q.where(DiscoveredVideo.status.in_(["new", "duplicate"]), ~DiscoveredVideo.score.has())
            videos = list(s.scalars(q))
            if not videos:
                return counts
            own, others = self._profiles(s, channel)
            corpus = [tokens(f"{v.title} {v.description}") for v in s.scalars(
                select(DiscoveredVideo).where(DiscoveredVideo.channel_id == channel.id).limit(2000))]
            scorer = RelevanceScorer(own, others, corpus, self.high, self.review)
            camps = {c.id: c for c in s.scalars(select(Campaign).where(Campaign.channel_id == channel.id))}

            for v in videos:
                kw = s.get(Keyword, v.keyword_id).term if v.keyword_id else None
                camp = camps.get(v.campaign_id)
                b = scorer.score(
                    VideoInput(title=v.title, description=v.description, tags=v.tags or [], published_at=v.published_at,
                               default_language=v.default_language, default_audio_language=v.default_audio_language,
                               made_for_kids=v.made_for_kids, comments_enabled=v.comments_enabled),
                    keyword=kw, max_age_days=camp.max_age_days if camp else 180,
                )
                if v.duplicate_of_id is not None:
                    b.classification = DISCARD
                    b.rationale["flags"].append("near-duplicate of an already discovered video")
                row = v.score or RelevanceScore(discovered_video_id=v.id, channel_id=v.channel_id, campaign_id=v.campaign_id)
                row.topic_score, row.title_score, row.description_score = b.topic, b.title, b.description
                row.audience_score, row.freshness_score, row.total = b.audience, b.freshness, b.total
                row.classification, row.rationale = b.classification, b.rationale
                row.engine_version, row.scored_at = ENGINE_VERSION, utcnow()
                if v.score is None:
                    s.add(row)
                    v.score = row
                if v.status in ("new", "scored", "discarded"):
                    v.status = "discarded" if b.classification == DISCARD else "scored"
                counts["duplicate" if v.duplicate_of_id else b.classification] += 1
        log.info("Scored %s: %s", slug, counts)
        return counts


def breakdown_dict(b: ScoreBreakdown) -> dict:
    return asdict(b)
