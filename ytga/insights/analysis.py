"""Pure analysis functions for competitor & content discovery (no I/O, easy to test)."""
from __future__ import annotations

import math
import statistics
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone

from ..relevance.text import STOPWORDS, find_terms, tokens

_EXTRA_STOP = {"explained", "explain", "how", "what", "why", "guide", "tutorial", "beginner", "beginners", "learn",
               "complete", "everything", "need", "know", "day", "year", "today", "2024", "2025", "2026", "2027",
               "india", "indian", "hindi", "english"}


@dataclass
class VideoStat:
    video_id: str
    title: str
    channel_id: str
    channel_title: str
    published_at: datetime | None
    views: int = 0
    likes: int = 0
    comments: int = 0
    tags: list[str] = field(default_factory=list)
    query: str = ""

    def age_days(self, now: datetime) -> float:
        if not self.published_at:
            return 365.0
        pub = self.published_at if self.published_at.tzinfo else self.published_at.replace(tzinfo=timezone.utc)
        return max(1.0, (now - pub).total_seconds() / 86400)

    def velocity(self, now: datetime) -> float:
        """Views per day since publication."""
        return self.views / self.age_days(now)

    def engagement_rate(self) -> float:
        return (self.likes + self.comments) / self.views if self.views else 0.0

    @property
    def url(self) -> str:
        return f"https://www.youtube.com/watch?v={self.video_id}"


def top_creators(videos: list[VideoStat], now: datetime, limit: int = 15) -> list[dict]:
    groups: dict[str, list[VideoStat]] = defaultdict(list)
    for v in videos:
        if v.channel_id:
            groups[v.channel_id].append(v)
    out = []
    for cid, vs in groups.items():
        vel = [v.velocity(now) for v in vs]
        out.append({
            "channel_id": cid, "channel_title": vs[0].channel_title, "videos_in_niche": len(vs),
            "total_views": sum(v.views for v in vs), "median_views_per_day": round(statistics.median(vel), 1),
            "avg_engagement_rate": round(statistics.mean(v.engagement_rate() for v in vs), 4),
            "queries": sorted({v.query for v in vs if v.query}),
            "url": f"https://www.youtube.com/channel/{cid}",
        })
    # presence in the niche matters as much as raw reach
    out.sort(key=lambda r: (r["videos_in_niche"] * math.log10(10 + r["median_views_per_day"])), reverse=True)
    return out[:limit]


def popular_videos(videos: list[VideoStat], now: datetime, limit: int = 20) -> list[dict]:
    ranked = sorted(videos, key=lambda v: v.velocity(now), reverse=True)
    seen, out = set(), []
    for v in ranked:
        if v.video_id in seen:
            continue
        seen.add(v.video_id)
        out.append({"title": v.title, "channel_title": v.channel_title, "views": v.views,
                    "views_per_day": round(v.velocity(now), 1), "age_days": round(v.age_days(now)),
                    "engagement_rate": round(v.engagement_rate(), 4), "url": v.url, "query": v.query})
        if len(out) >= limit:
            break
    return out


def _phrases(text: str) -> set[str]:
    toks = [t for t in tokens(text) if t not in _EXTRA_STOP and t not in STOPWORDS and not t.isdigit() and len(t) > 2]
    grams = set(toks)
    grams |= {f"{a} {b}" for a, b in zip(toks, toks[1:])}
    return grams


def emerging_topics(videos: list[VideoStat], now: datetime, recent_days: int = 30, min_recent: int = 2,
                    limit: int = 15) -> list[dict]:
    """Phrases over-represented in recent uploads (weighted by views/day) versus older ones."""
    recent, older = Counter(), Counter()
    recent_vel: dict[str, list[float]] = defaultdict(list)
    n_recent = n_older = 0
    for v in videos:
        phrases = _phrases(f"{v.title} {' '.join(v.tags[:10])}")
        if v.age_days(now) <= recent_days:
            n_recent += 1
            recent.update(phrases)
            for p in phrases:
                recent_vel[p].append(v.velocity(now))
        else:
            n_older += 1
            older.update(phrases)
    if not n_recent:
        return []
    out = []
    for p, c in recent.items():
        if c < min_recent:
            continue
        r_share = c / n_recent
        o_share = older.get(p, 0) / max(1, n_older)
        growth = (r_share + 0.01) / (o_share + 0.01)
        if growth < 1.5:
            continue
        momentum = statistics.median(recent_vel[p])
        out.append({"topic": p, "recent_videos": c, "older_videos": older.get(p, 0), "growth": round(growth, 2),
                    "median_views_per_day": round(momentum, 1),
                    "score": round(growth * math.log10(10 + momentum) * math.log2(1 + c), 2)})
    out.sort(key=lambda r: r["score"], reverse=True)
    # drop unigrams already covered by a stronger bigram
    final, covered = [], set()
    for r in out:
        words = set(r["topic"].split())
        if len(words) == 1 and words & covered:
            continue
        covered |= words
        final.append(r)
        if len(final) >= limit:
            break
    return final


def content_gaps(videos: list[VideoStat], now: datetime, candidate_terms: dict[str, list[str]],
                 own_titles: list[str], limit: int = 15) -> list[dict]:
    """Concepts with strong audience demand (views/day) but few strong videos, weighted down
    when our own channel already covers them."""
    own_text = " \n ".join(own_titles)
    rows = []
    for topic, terms in candidate_terms.items():
        for term in terms:
            matching = [v for v in videos if find_terms(f"{v.title} {' '.join(v.tags[:10])}", [term])]
            if len(matching) < 1:
                continue
            vel = [v.velocity(now) for v in matching]
            demand = statistics.median(vel)
            fresh_supply = sum(1 for v in matching if v.age_days(now) <= 90)
            covered = bool(own_titles) and bool(find_terms(own_text, [term]))
            score = math.log10(10 + demand) / math.log2(2 + fresh_supply) * (0.3 if covered else 1.0)
            rows.append({"topic": topic, "term": term, "videos": len(matching), "recent_videos_90d": fresh_supply,
                         "median_views_per_day": round(demand, 1), "covered_by_us": covered,
                         "gap_score": round(score, 3)})
    rows.sort(key=lambda r: r["gap_score"], reverse=True)
    seen, out = set(), []
    for r in rows:
        if r["term"].lower() in seen:
            continue
        seen.add(r["term"].lower())
        out.append(r)
        if len(out) >= limit:
            break
    return out


IDEA_TEMPLATES = {
    "analytical": [
        "{Term} explained: how it actually works",
        "{Term} in {year}: what has changed and what hasn't",
        "The trade-offs of {term} nobody talks about",
        "Getting started with {term}: a practical walkthrough",
        "Is {term} overhyped? A practical look",
    ],
    "cultural": [
        "The story behind {Term}",
        "{Term}: rituals, meaning and regional variations",
        "The origins of {Term} explained",
        "Why {Term} matters: history and meaning",
        "{Term} explained for first-time visitors",
    ],
    "default": ["{Term} explained", "A beginner's guide to {term}", "What most people miss about {term}"],
}


GENERIC_SEEDS = {"future", "trend", "trends", "emerging", "prediction", "outlook", "tech", "technology", "history",
                 "culture", "india", "indian", "tradition", "traditions", "festival", "heritage", "innovation",
                 "product", "platform", "device", "2026", "2027"}


def _term(term: str) -> str:
    from ..comments.templates import display_term

    return display_term(term)


def _cap(term: str) -> str:
    t = _term(term)
    return t[:1].upper() + t[1:]


def video_ideas(gaps: list[dict], emerging: list[dict], template_set: str, limit: int = 12,
                year: int | None = None) -> list[dict]:
    templates = IDEA_TEMPLATES.get(template_set) or IDEA_TEMPLATES["default"]
    year = year or datetime.now(timezone.utc).year
    seeds = [(g["term"], "content gap", g["gap_score"]) for g in gaps if not g["covered_by_us"]]
    seeds += [(e["topic"], "emerging topic", e["score"]) for e in emerging]
    from ..relevance.text import phrase_tokens

    seeds = [sd for sd in seeds if sd[0].lower() not in GENERIC_SEEDS]
    ideas, used = [], []

    def fresh(t: str) -> bool:
        st = set(phrase_tokens(t))     # 'agents' after 'AI agents' is the same idea
        return bool(st) and not any(st <= u or u <= st for u in used)

    for i, (term, why, strength) in enumerate(seeds):
        if not fresh(term):
            continue
        used.append(set(phrase_tokens(term)))
        other = next((sd[0] for sd in seeds if fresh(sd[0])), None)
        for j in range(len(templates)):
            tpl = templates[(i + j) % len(templates)]
            if "{Other}" in tpl and not other:
                continue
            title = tpl.format(Term=_cap(term), term=_term(term), Other=_term(other or ""), year=year)
            ideas.append({"idea": title, "based_on": term, "reason": why, "strength": strength})
            break
        if len(ideas) >= limit:
            break
    return ideas
