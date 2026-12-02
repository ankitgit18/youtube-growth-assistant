"""Channel / campaign / keyword management (used by the CLI and dashboard)."""
from __future__ import annotations

import logging
from pathlib import Path

import yaml
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..db.models import Campaign, Channel, Keyword
from .config_schema import CampaignConfig, ChannelConfig, ChannelsFile

log = logging.getLogger(__name__)


def load_channels_file(path: Path) -> ChannelsFile:
    if not path.exists():
        raise FileNotFoundError(
            f"Channel config not found at {path}. Copy config/channels.example.yaml to config/channels.yaml."
        )
    with path.open("r", encoding="utf-8") as fh:
        raw = yaml.safe_load(fh) or {}
    return ChannelsFile.model_validate(raw)


class ChannelService:
    def __init__(self, session: Session):
        self.s = session

    # ---------------- queries ----------------
    def list_channels(self, enabled_only: bool = False) -> list[Channel]:
        q = select(Channel).order_by(Channel.name)
        if enabled_only:
            q = q.where(Channel.enabled.is_(True))
        return list(self.s.scalars(q))

    def get(self, slug_or_id: str | int) -> Channel | None:
        if isinstance(slug_or_id, int) or str(slug_or_id).isdigit():
            return self.s.get(Channel, int(slug_or_id))
        return self.s.scalar(select(Channel).where(Channel.slug == slug_or_id))

    def require(self, slug_or_id: str | int) -> Channel:
        ch = self.get(slug_or_id)
        if ch is None:
            raise ValueError(f"Unknown channel: {slug_or_id}")
        return ch

    # ---------------- mutations ----------------
    def upsert_channel(self, cfg: ChannelConfig) -> Channel:
        ch = self.get(cfg.slug)
        if ch is None:
            ch = Channel(slug=cfg.slug, name=cfg.name)
            self.s.add(ch)
            log.info("Created channel %s", cfg.slug)
        ch.name = cfg.name
        if cfg.youtube_channel_id:
            ch.youtube_channel_id = cfg.youtube_channel_id
        ch.channel_url = cfg.channel_url
        ch.description = cfg.description
        ch.tone = cfg.tone
        ch.tone_guidelines = cfg.tone_guidelines
        ch.template_set = cfg.template_set
        ch.allow_links = cfg.allow_links
        ch.utm_campaign = cfg.utm_campaign
        ch.enabled = cfg.enabled
        ch.topics = list(cfg.topics)
        ch.concepts = {k: list(v) for k, v in cfg.concepts.items()}
        ch.audience = cfg.audience.model_dump()
        ch.negative_keywords = list(cfg.negative_keywords)
        self.s.flush()
        for camp in cfg.campaigns:
            self.upsert_campaign(ch, camp)
        return ch

    def upsert_campaign(self, channel: Channel, cfg: CampaignConfig) -> Campaign:
        camp = self.s.scalar(
            select(Campaign).where(Campaign.channel_id == channel.id, Campaign.name == cfg.name)
        )
        if camp is None:
            camp = Campaign(channel_id=channel.id, name=cfg.name)
            self.s.add(camp)
        camp.description = cfg.description
        camp.enabled = cfg.enabled
        camp.search_limit = cfg.search_limit
        camp.max_age_days = cfg.max_age_days
        camp.region_code = cfg.region_code
        camp.relevance_language = cfg.relevance_language
        camp.search_order = cfg.search_order
        self.s.flush()
        self.set_keywords(camp, cfg.keywords, replace=False)
        return camp

    def set_keywords(self, campaign: Campaign, terms: list[str], replace: bool = True) -> list[Keyword]:
        """Add keywords; with replace=True, keywords not in ``terms`` are disabled (history is kept)."""
        wanted = {" ".join(t.split()).lower(): " ".join(t.split()) for t in terms if t.strip()}
        existing = {k.term.lower(): k for k in self.s.scalars(select(Keyword).where(Keyword.campaign_id == campaign.id))}
        for low, term in wanted.items():
            if low in existing:
                existing[low].enabled = True
            else:
                kw = Keyword(campaign_id=campaign.id, channel_id=campaign.channel_id, term=term)
                self.s.add(kw)
                existing[low] = kw
        if replace:
            for low, kw in existing.items():
                if low not in wanted:
                    kw.enabled = False
        self.s.flush()
        return [k for k in existing.values() if k.enabled]

    def set_enabled(self, slug_or_id: str | int, enabled: bool) -> Channel:
        ch = self.require(slug_or_id)
        ch.enabled = enabled
        self.s.flush()
        return ch

    def sync_from_file(self, path: Path) -> list[Channel]:
        cfg = load_channels_file(path)
        return [self.upsert_channel(c) for c in cfg.channels]

    def export_config(self) -> dict:
        """Serialise DB state back into the YAML structure (for backups / sharing)."""
        out = []
        for ch in self.list_channels():
            out.append(
                {
                    "slug": ch.slug,
                    "name": ch.name,
                    "youtube_channel_id": ch.youtube_channel_id or "",
                    "channel_url": ch.channel_url,
                    "description": ch.description,
                    "tone": ch.tone,
                    "tone_guidelines": ch.tone_guidelines,
                    "template_set": ch.template_set,
                    "allow_links": ch.allow_links,
                    "utm_campaign": ch.utm_campaign,
                    "enabled": ch.enabled,
                    "topics": ch.topics,
                    "concepts": ch.concepts,
                    "audience": ch.audience,
                    "negative_keywords": ch.negative_keywords,
                    "campaigns": [
                        {
                            "name": c.name,
                            "description": c.description,
                            "enabled": c.enabled,
                            "search_limit": c.search_limit,
                            "max_age_days": c.max_age_days,
                            "region_code": c.region_code,
                            "relevance_language": c.relevance_language,
                            "search_order": c.search_order,
                            "keywords": [k.term for k in c.keywords if k.enabled],
                        }
                        for c in ch.campaigns
                    ],
                }
            )
        return {"channels": out}
