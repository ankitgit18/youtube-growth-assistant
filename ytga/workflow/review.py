"""Human review queue: edit → approve / reject, with a full audit trail.

State machine for ``comment_drafts.status``::

    pending_review ──approve──▶ approved ──publish──▶ published
         │  ▲                      │
       reject│ reopen            reopen               (failed ──retry──▶ published)
         ▼  │                      ▼
       rejected               pending_review
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime
from urllib.parse import urlparse

from sqlalchemy import select

from ..comments.safety import check_comment
from ..db.models import Approval, Channel, CommentDraft, DiscoveredVideo, RelevanceScore
from ..db.session import Database
from ..relevance.engine import HIGH

log = logging.getLogger(__name__)


class ReviewError(ValueError):
    pass


@dataclass
class QueueItem:
    draft_id: int
    channel_slug: str
    channel_name: str
    campaign_id: int
    video_id: str
    video_url: str
    title: str
    description: str
    creator: str
    published_at: datetime | None
    score: float | None
    classification: str | None
    rationale: dict
    suggested_text: str
    edited_text: str | None
    final_text: str
    resource_url: str | None
    source: str
    status: str
    allow_links: bool
    created_at: datetime


class ReviewService:
    def __init__(self, db: Database, reviewer: str = "local-user"):
        self.db = db
        self.reviewer = reviewer

    # ------------------------------------------------------------- queries
    def queue(self, status: str | list[str] | None = "pending_review", channel_slug: str | None = None,
              limit: int = 200) -> list[QueueItem]:
        with self.db.session() as s:
            q = (select(CommentDraft, DiscoveredVideo, Channel, RelevanceScore)
                 .join(DiscoveredVideo, CommentDraft.discovered_video_id == DiscoveredVideo.id)
                 .join(Channel, CommentDraft.channel_id == Channel.id)
                 .outerjoin(RelevanceScore, RelevanceScore.discovered_video_id == DiscoveredVideo.id)
                 .order_by(RelevanceScore.total.desc().nullslast(), CommentDraft.created_at))
            if status:
                q = q.where(CommentDraft.status.in_([status] if isinstance(status, str) else status))
            if channel_slug:
                q = q.where(Channel.slug == channel_slug)
            out = []
            for d, v, ch, sc in s.execute(q.limit(limit)):
                out.append(QueueItem(
                    draft_id=d.id, channel_slug=ch.slug, channel_name=ch.name, campaign_id=d.campaign_id,
                    video_id=v.video_id, video_url=v.url, title=v.title, description=v.description or "",
                    creator=v.yt_channel_title, published_at=v.published_at,
                    score=sc.total if sc else None, classification=sc.classification if sc else None,
                    rationale=(sc.rationale if sc else {}) or {}, suggested_text=d.suggested_text,
                    edited_text=d.edited_text, final_text=d.final_text, resource_url=d.resource_url,
                    source=d.source, status=d.status, allow_links=ch.allow_links, created_at=d.created_at))
            return out

    def history(self, draft_id: int) -> list[Approval]:
        with self.db.session() as s:
            return list(s.scalars(select(Approval).where(Approval.draft_id == draft_id).order_by(Approval.created_at)))

    # ----------------------------------------------------------- mutations
    def edit(self, draft_id: int, text: str, notes: str = "") -> list[str]:
        """Save an edited version. Returns policy warnings (an edit with problems cannot be approved)."""
        text = (text or "").strip()
        with self.db.session() as s:
            d = self._get(s, draft_id)
            if d.status not in ("pending_review", "rejected", "approved"):
                raise ReviewError(f"Draft in status '{d.status}' cannot be edited")
            if text == d.suggested_text:
                d.edited_text = None
            else:
                d.edited_text = text
            if d.status == "approved":  # editing an approved draft sends it back for approval
                d.status = "pending_review"
            self._log(s, d, "edit", notes)
            return check_comment(d.final_text, self._source(s, d)).problems

    def set_resource_url(self, draft_id: int, url: str | None, confirm_relevant: bool = False) -> None:
        """Attach an optional resource URL. Only allowed when the channel permits links,
        the video is highly relevant, and the reviewer explicitly confirms it adds value."""
        with self.db.session() as s:
            d = self._get(s, draft_id)
            if not url:
                d.resource_url = None
                self._log(s, d, "edit", "resource URL removed")
                return
            ch = s.get(Channel, d.channel_id)
            sc = s.scalar(select(RelevanceScore).where(RelevanceScore.discovered_video_id == d.discovered_video_id))
            if not ch.allow_links:
                raise ReviewError("Links are disabled for this channel (allow_links: false).")
            if sc is None or sc.classification != HIGH:
                raise ReviewError("Resource links are only allowed on highly relevant videos.")
            if not confirm_relevant:
                raise ReviewError("Confirm that the link directly adds value to this specific discussion.")
            p = urlparse(url.strip())
            if p.scheme != "https" or not p.netloc:
                raise ReviewError("Resource URL must be a valid https URL.")
            d.resource_url = url.strip()
            if d.status == "approved":
                d.status = "pending_review"
            self._log(s, d, "edit", f"resource URL set: {d.resource_url}")

    def approve(self, draft_id: int, notes: str = "") -> None:
        with self.db.session() as s:
            d = self._get(s, draft_id)
            if d.status != "pending_review":
                raise ReviewError(f"Only drafts pending review can be approved (status: {d.status})")
            problems = check_comment(d.final_text, self._source(s, d)).problems
            if problems:
                raise ReviewError("Fix these issues before approving: " + "; ".join(problems))
            d.status = "approved"
            self._log(s, d, "approve", notes)

    def reject(self, draft_id: int, notes: str = "") -> None:
        with self.db.session() as s:
            d = self._get(s, draft_id)
            if d.status not in ("pending_review", "approved", "failed"):
                raise ReviewError(f"Draft in status '{d.status}' cannot be rejected")
            d.status = "rejected"
            self._log(s, d, "reject", notes)

    def reopen(self, draft_id: int, notes: str = "") -> None:
        with self.db.session() as s:
            d = self._get(s, draft_id)
            if d.status not in ("rejected", "approved", "failed"):
                raise ReviewError(f"Draft in status '{d.status}' cannot be reopened")
            d.status = "pending_review"
            self._log(s, d, "reopen", notes)

    # ------------------------------------------------------------ helpers
    @staticmethod
    def _get(s, draft_id: int) -> CommentDraft:
        d = s.get(CommentDraft, draft_id)
        if d is None:
            raise ReviewError(f"Draft {draft_id} not found")
        return d

    @staticmethod
    def _source(s, d: CommentDraft) -> str:
        v = s.get(DiscoveredVideo, d.discovered_video_id)
        return f"{v.title}\n{v.description}"

    def _log(self, s, d: CommentDraft, action: str, notes: str) -> None:
        s.add(Approval(draft_id=d.id, channel_id=d.channel_id, action=action, notes=notes or "",
                       reviewer=self.reviewer, text_snapshot=d.final_text))
        log.info("Draft %s: %s by %s", d.id, action, self.reviewer)
