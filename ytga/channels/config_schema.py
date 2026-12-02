"""Pydantic schema for the YAML channel configuration file."""
from __future__ import annotations

import re

from pydantic import BaseModel, Field, field_validator

SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9\-]{1,62}$")


class AudienceConfig(BaseModel):
    description: str = ""
    languages: list[str] = Field(default_factory=lambda: ["en"])
    signal_terms: list[str] = Field(default_factory=list)


class CampaignConfig(BaseModel):
    name: str
    description: str = ""
    enabled: bool = True
    search_limit: int = Field(25, ge=1, le=50)
    max_age_days: int = Field(180, ge=1, le=3650)
    region_code: str | None = None
    relevance_language: str | None = None
    search_order: str = "relevance"
    keywords: list[str] = Field(default_factory=list)

    @field_validator("search_order")
    @classmethod
    def _order(cls, v: str) -> str:
        allowed = {"relevance", "date", "viewCount", "rating"}
        if v not in allowed:
            raise ValueError(f"search_order must be one of {sorted(allowed)}")
        return v

    @field_validator("keywords", mode="before")
    @classmethod
    def _kw_to_str(cls, v):
        return [str(t) for t in v] if isinstance(v, list) else v

    @field_validator("keywords")
    @classmethod
    def _kw(cls, v: list[str]) -> list[str]:
        seen, out = set(), []
        for k in v:
            k = " ".join(k.split())
            if k and k.lower() not in seen:
                seen.add(k.lower())
                out.append(k)
        return out


class ChannelConfig(BaseModel):
    slug: str
    name: str
    youtube_channel_id: str | None = None
    channel_url: str | None = None
    description: str = ""
    tone: str = ""
    tone_guidelines: str = ""
    template_set: str = ""
    allow_links: bool = False
    utm_campaign: str | None = None
    enabled: bool = True
    topics: list[str] = Field(default_factory=list)
    concepts: dict[str, list[str]] = Field(default_factory=dict)
    audience: AudienceConfig = Field(default_factory=AudienceConfig)
    negative_keywords: list[str] = Field(default_factory=list)
    campaigns: list[CampaignConfig] = Field(default_factory=list)

    @field_validator("concepts", mode="before")
    @classmethod
    def _concepts_to_str(cls, v):
        # YAML turns bare numbers like 2026 into ints; vocabulary is always text.
        if isinstance(v, dict):
            return {str(k): [str(t) for t in (terms or [])] for k, terms in v.items()}
        return v

    @field_validator("topics", "negative_keywords", mode="before")
    @classmethod
    def _list_to_str(cls, v):
        return [str(t) for t in v] if isinstance(v, list) else v

    @field_validator("slug")
    @classmethod
    def _slug(cls, v: str) -> str:
        if not SLUG_RE.match(v):
            raise ValueError("slug must be lowercase letters, digits and dashes (2-63 chars)")
        return v

    @field_validator("youtube_channel_id")
    @classmethod
    def _ycid(cls, v: str | None) -> str | None:
        v = (v or "").strip() or None
        if v and not re.match(r"^UC[A-Za-z0-9_\-]{22}$", v):
            raise ValueError("youtube_channel_id must look like UCxxxxxxxxxxxxxxxxxxxxxx")
        return v

    @field_validator("channel_url")
    @classmethod
    def _url(cls, v: str | None) -> str | None:
        v = (v or "").strip() or None
        if v and not v.startswith("https://"):
            raise ValueError("channel_url must be an https URL")
        return v


class ChannelsFile(BaseModel):
    channels: list[ChannelConfig]

    @field_validator("channels")
    @classmethod
    def _unique(cls, v: list[ChannelConfig]) -> list[ChannelConfig]:
        slugs = [c.slug for c in v]
        if len(slugs) != len(set(slugs)):
            raise ValueError("channel slugs must be unique")
        return v
