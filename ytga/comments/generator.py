"""Creates comment drafts for relevant videos and puts them in the review queue."""
from __future__ import annotations

import logging
from urllib.parse import urlencode, urlparse, urlunparse, parse_qsl

from sqlalchemy import select

from ..db.models import Channel, CommentDraft, DiscoveredVideo, RelevanceScore
from ..db.session import Database
from ..discovery.dedupe import text_similarity
from ..relevance.engine import DISCARD, HIGH, REVIEW, ChannelProfile
from .llm import ClaudeCommentDrafter
from .safety import check_comment
from .templates import TemplateCommentGenerator, TemplatesFile, build_context

log = logging.getLogger(__name__)

MAX_SIMILARITY = 0.45   # max shingle similarity to any earlier draft from the same channel
HISTORY = 200           # how many earlier drafts to compare against


def tracking_url(channel_url: str | None, utm_campaign: str | None, video_id: str | None = None) -> str | None:
    """Channel URL with campaign-tracking parameters (for identification / analytics only)."""
    if not channel_url:
        return None
    parts = urlparse(channel_url)
    if parts.scheme != "https":
        return None
    q = dict(parse_qsl(parts.query))
    if utm_campaign:
        q.update({"utm_source": "youtube", "utm_medium": "comment", "utm_campaign": utm_campaign})
        if video_id:
            q["utm_content"] = video_id
    return urlunparse(parts._replace(query=urlencode(q)))


class CommentDraftService:
    def __init__(self, db: Database, templates: TemplatesFile, llm: ClaudeCommentDrafter | None = None,
                 linker=None):
        self.db = db
        self.gen = TemplateCommentGenerator(templates)
        self.llm = llm
        self.linker = linker  # optional promotion.LinkSuggester for "My videos" suggestions

    # ----------------------------------------------------------------- API
    def draft_channel(self, slug: str, include_review: bool = True, limit: int | None = 25) -> dict[str, int]:
        counts = {"created": 0, "skipped": 0}
        classes = [HIGH, REVIEW] if include_review else [HIGH]
        with self.db.session() as s:
            ch = s.scalar(select(Channel).where(Channel.slug == slug))
            if ch is None:
                raise ValueError(f"Unknown channel {slug}")
            q = (select(DiscoveredVideo).join(RelevanceScore)
                 .where(DiscoveredVideo.channel_id == ch.id, DiscoveredVideo.status == "scored",
                        RelevanceScore.classification.in_(classes), ~DiscoveredVideo.draft.has(),
                        DiscoveredVideo.comments_enabled.is_(True), DiscoveredVideo.made_for_kids.is_(False),
                        # never comment on our own uploads
                        DiscoveredVideo.yt_channel_id != (ch.youtube_channel_id or ""))
                 .order_by(RelevanceScore.total.desc()))
            if limit:
                q = q.limit(limit)
            videos = list(s.scalars(q))
            ids = [v.id for v in videos]
        for vid in ids:
            if self.draft_video(vid) is not None:
                counts["created"] += 1
            else:
                counts["skipped"] += 1
        if self.linker is not None:
            counts["own_video_links"] = self.linker.assign(slug)
        log.info("Drafting for %s: %s", slug, counts)
        return counts

    def draft_video(self, discovered_video_id: int, regenerate: bool = False) -> int | None:
        with self.db.session() as s:
            v = s.get(DiscoveredVideo, discovered_video_id)
            if v is None:
                raise ValueError("Unknown video")
            if v.score is None or v.score.classification == DISCARD:
                log.info("Not drafting for %s: not classified as relevant", v.video_id)
                return None
            if v.draft is not None and not regenerate:
                return v.draft.id
            if v.draft is not None and v.draft.status in ("approved", "published"):
                raise ValueError("Cannot regenerate a draft that is already approved or published")
            ch = s.get(Channel, v.channel_id)
            recent = [d.final_text for d in s.scalars(
                select(CommentDraft).where(CommentDraft.channel_id == ch.id, CommentDraft.discovered_video_id != v.id)
                .order_by(CommentDraft.created_at.desc()).limit(HISTORY))]
            recent_tpl = {t for t in s.scalars(
                select(CommentDraft.template_id).where(CommentDraft.channel_id == ch.id)
                .order_by(CommentDraft.created_at.desc()).limit(4)) if t}
            profile = ChannelProfile.from_channel(ch, [])
            topic_terms = {t: profile.concepts.get(t, []) for t in profile.topics}
            ctx = build_context(v.video_id, v.title, v.description or "", topic_terms,
                                (v.score.rationale or {}).get("matched_topics"))

            text, source, template_id, grounding = None, None, None, {}
            if self.llm is not None:
                draft = self.llm.draft(channel_name=ch.name, channel_description=ch.description, tone=ch.tone,
                                       tone_guidelines=ch.tone_guidelines, title=v.title, description=v.description or "",
                                       recent_comments=recent[:10])
                if draft and self._acceptable(draft.text, ctx.source_text, recent):
                    text, source, grounding = draft.text, "llm", {"grounded_on": draft.grounded_on, "model": draft.model}
            if text is None:
                for tid, candidate in self.gen.candidates(ch.template_set or "default", ctx, recent_tpl):
                    if self._acceptable(candidate, ctx.source_text, recent):
                        text, source, template_id = candidate, "template", tid
                        grounding = {"focus": ctx.focus, "aspect": ctx.aspect, "topics": ctx.topics}
                        break
            if text is None:
                log.info("No acceptable draft for %s (focus=%s)", v.video_id, ctx.focus)
                return None

            d = v.draft
            if d is None:
                d = CommentDraft(discovered_video_id=v.id, channel_id=v.channel_id, campaign_id=v.campaign_id,
                                 suggested_text=text)
                s.add(d)
            d.suggested_text, d.edited_text, d.source, d.template_id = text, None, source, template_id
            d.grounding, d.status, d.resource_url = grounding, "pending_review", None
            d.own_video_id, d.resource_note = None, None
            v.status = "drafted"
            s.flush()
            return d.id

    @staticmethod
    def _acceptable(text: str, source_text: str, recent: list[str]) -> bool:
        res = check_comment(text, source_text)
        if not res.ok:
            log.debug("Draft rejected by safety: %s", res.problems)
            return False
        if any(text_similarity(text, r) > MAX_SIMILARITY for r in recent):
            log.debug("Draft too similar to an earlier comment")
            return False
        return True
