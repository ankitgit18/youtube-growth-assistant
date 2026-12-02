"""Suggest one of your own videos for highly relevant comment drafts.

A link is only suggested when ALL of these hold:
* the channel has ``allow_links: true``
* the discovered video is classified *highly relevant* and is not one of ours
* one of our videos genuinely matches it (shared topic vocabulary AND text similarity)
* the channel stays under its link share (default ≤ 20 % of comments in the last 7 days)
* the same video of ours was not suggested more than N times this week
* we have not already linked that video on the same creator's channel

Every suggestion is still just part of a draft: you see it, can change or
remove it, and nothing is posted until you approve and publish.
"""
from __future__ import annotations

import logging
import math
from dataclasses import dataclass
from datetime import timedelta

from sqlalchemy import func, select

from ..db.models import Channel, CommentDraft, DiscoveredVideo, OwnVideo, RelevanceScore, utcnow
from ..db.session import Database
from ..relevance.engine import HIGH, ChannelProfile
from ..relevance.text import TfidfModel, find_terms, tokens

log = logging.getLogger(__name__)

MIN_MATCH = 0.30
WINDOW = timedelta(days=7)

NOTES = {
    "analytical": "We go deeper into this in a video on our channel: {title}",
    "cultural": "If you'd like to explore this further, our channel has a video on it: {title}",
    "default": "Related video from our channel: {title}",
}


@dataclass
class Match:
    own_video_id: int
    title: str
    score: float
    shared_terms: list[str]


def _doc(title: str, summary: str, description: str, tags: list[str]) -> str:
    return f"{title} {title} {summary} {' '.join(tags or [])} {description}"


def match_videos(target: DiscoveredVideo, own: list[OwnVideo], vocabulary: list[str]) -> list[Match]:
    """Rank our videos by how well they fit the discovered video (best first, only real matches)."""
    if not own:
        return []
    target_text = _doc(target.title, "", target.description or "", target.tags or [])
    own_texts = [_doc(o.title, o.summary, o.description, o.tags) for o in own]
    model = TfidfModel([tokens(t) for t in own_texts + [target_text]])
    tvec = model.vector(tokens(target_text))
    target_terms = {t.lower() for t in find_terms(target_text, vocabulary)}
    out = []
    for o, text in zip(own, own_texts):
        sim = model.cosine(tvec, model.vector(tokens(text)))
        shared = sorted({t for t in find_terms(text, vocabulary) if t.lower() in target_terms})
        if not shared:
            continue  # require at least one common concept, not just common words
        score = 0.7 * min(1.0, sim / 0.35) + 0.3 * min(1.0, len(shared) / 2)
        if score >= MIN_MATCH:
            out.append(Match(o.id, o.title, round(score, 3), shared[:5]))
    out.sort(key=lambda m: m.score, reverse=True)
    return out


def build_note(template_set: str, own: OwnVideo) -> str:
    title = own.title.strip()
    note = NOTES.get(template_set, NOTES["default"]).format(title=f"“{title}”")
    if own.summary and own.summary.strip().lower() != title.lower():
        note += f" ({own.summary.strip().rstrip('.')})"
    return note


class LinkSuggester:
    def __init__(self, db: Database, max_share: float = 0.2, max_per_video_per_week: int = 3):
        self.db = db
        self.max_share = max_share
        self.max_per_video = max_per_video_per_week

    def budget(self, s, channel_id: int, extra_drafts: int = 0) -> int:
        """How many more link suggestions fit under the channel's link share."""
        since = utcnow() - WINDOW
        active = s.scalar(select(func.count(CommentDraft.id)).where(
            CommentDraft.channel_id == channel_id, CommentDraft.status != "rejected",
            CommentDraft.created_at >= since)) or 0
        linked = s.scalar(select(func.count(CommentDraft.id)).where(
            CommentDraft.channel_id == channel_id, CommentDraft.status != "rejected",
            CommentDraft.created_at >= since, CommentDraft.own_video_id.is_not(None))) or 0
        allowed = max(1, math.floor(self.max_share * (active + extra_drafts)))
        return max(0, allowed - linked)

    def candidates(self, s, draft: CommentDraft) -> list[Match]:
        """Our videos that may be attached to this draft right now (all rules applied)."""
        ch = s.get(Channel, draft.channel_id)
        v = s.get(DiscoveredVideo, draft.discovered_video_id)
        sc = s.scalar(select(RelevanceScore).where(RelevanceScore.discovered_video_id == v.id))
        if not ch.allow_links or sc is None or sc.classification != HIGH:
            return []
        if ch.youtube_channel_id and v.yt_channel_id == ch.youtube_channel_id:
            return []
        own = list(s.scalars(select(OwnVideo).where(OwnVideo.channel_id == ch.id, OwnVideo.enabled.is_(True),
                                                    OwnVideo.video_id != v.video_id)))
        vocab = ChannelProfile.from_channel(ch, []).all_terms
        since = utcnow() - WINDOW
        out = []
        for m in match_videos(v, own, vocab):
            weekly = s.scalar(select(func.count(CommentDraft.id)).where(
                CommentDraft.own_video_id == m.own_video_id, CommentDraft.status != "rejected",
                CommentDraft.created_at >= since, CommentDraft.id != draft.id)) or 0
            if weekly >= self.max_per_video:
                continue
            same_creator = s.scalar(select(func.count(CommentDraft.id))
                                    .join(DiscoveredVideo, CommentDraft.discovered_video_id == DiscoveredVideo.id)
                                    .where(CommentDraft.own_video_id == m.own_video_id,
                                           CommentDraft.status != "rejected", CommentDraft.id != draft.id,
                                           DiscoveredVideo.yt_channel_id == v.yt_channel_id)) or 0
            if same_creator:
                continue
            out.append(m)
        return out

    def assign(self, channel_slug: str) -> int:
        """Attach our best-matching videos to pending drafts, strongest matches first, within budget."""
        assigned = 0
        with self.db.session() as s:
            ch = s.scalar(select(Channel).where(Channel.slug == channel_slug))
            if ch is None or not ch.allow_links:
                return 0
            pending = list(s.scalars(select(CommentDraft).where(
                CommentDraft.channel_id == ch.id, CommentDraft.status == "pending_review",
                CommentDraft.own_video_id.is_(None), CommentDraft.resource_url.is_(None))))
            ranked = []
            for d in pending:
                c = self.candidates(s, d)
                if c:
                    ranked.append((c[0].score, d, c[0]))
            ranked.sort(key=lambda r: r[0], reverse=True)
            for _, d, m in ranked:
                if self.budget(s, ch.id) <= 0:
                    break
                # re-check per-video / per-creator limits after earlier assignments in this loop
                fresh = {c.own_video_id: c for c in self.candidates(s, d)}
                if m.own_video_id not in fresh:
                    continue
                own = s.get(OwnVideo, m.own_video_id)
                d.own_video_id, d.resource_url = own.id, own.url
                d.resource_note = build_note(ch.template_set or "default", own)
                d.grounding = {**(d.grounding or {}), "own_video_match": {"score": m.score, "shared": m.shared_terms}}
                s.flush()
                assigned += 1
        if assigned:
            log.info("Suggested own-video links on %d drafts for %s", assigned, channel_slug)
        return assigned
