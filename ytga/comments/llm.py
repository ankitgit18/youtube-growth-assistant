"""Optional LLM-based comment drafting with Claude (Anthropic API).

Enabled with YTGA_LLM_ENABLED=true and an ANTHROPIC_API_KEY in the
environment (never hardcoded). The model only sees the video's title and
description and is instructed to stay strictly grounded in them. Output is
structured JSON; the result still passes through the same safety checks and
human review as template drafts. If the model declines or anything fails,
the caller falls back to templates.
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass

log = logging.getLogger(__name__)

OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "skip": {"type": "boolean", "description": "true if no genuinely useful, relevant comment is possible"},
        "skip_reason": {"type": "string"},
        "comment": {"type": "string"},
        "grounded_on": {
            "type": "array", "items": {"type": "string"},
            "description": "short quotes from the title/description that the comment refers to",
        },
    },
    "required": ["skip", "skip_reason", "comment", "grounded_on"],
    "additionalProperties": False,
}

SYSTEM_PROMPT = """You draft a single YouTube comment on behalf of a YouTube channel that wants to take part \
in genuine community discussion. A human will review and edit every draft before anything is posted.

Rules:
- Respond to the specific content of this video, using only the title and description provided. \
Do not state facts, figures, dates or claims that are not in them.
- Never invent personal experiences, anecdotes, credentials or opinions attributed to real people.
- No links, no channel names, no requests to subscribe or visit anything, no hashtags, no emojis.
- 1 to 3 sentences, under 350 characters. Add value: a thoughtful observation tied to the video or an open question \
that invites discussion.
- Follow the channel's tone and guidelines.
- If the video is off-topic for the channel, sensitive, or you cannot add anything genuine, set skip=true."""


@dataclass
class LLMDraft:
    text: str
    grounded_on: list[str]
    model: str


class LLMUnavailable(Exception):
    pass


class ClaudeCommentDrafter:
    def __init__(self, model: str = "claude-opus-5-5", use_fallbacks: bool = True, client=None):
        self.model = model
        self.use_fallbacks = use_fallbacks
        if client is None:
            try:
                import anthropic
            except ImportError as exc:  # pragma: no cover
                raise LLMUnavailable("anthropic package not installed") from exc
            client = anthropic.Anthropic()  # credentials from ANTHROPIC_API_KEY / environment
        self.client = client

    def draft(self, *, channel_name: str, channel_description: str, tone: str, tone_guidelines: str,
              title: str, description: str, recent_comments: list[str] | None = None) -> LLMDraft | None:
        import anthropic

        avoid = "\n".join(f"- {c}" for c in (recent_comments or [])[:10]) or "(none)"
        user = (
            f"<channel>\nName: {channel_name}\nAbout: {channel_description}\nTone: {tone}\n"
            f"Guidelines: {tone_guidelines}\n</channel>\n\n"
            f"<video>\nTitle: {title}\nDescription:\n{description or '(no description)'}\n</video>\n\n"
            f"<recent_drafts_to_avoid_repeating>\n{avoid}\n</recent_drafts_to_avoid_repeating>\n\n"
            "Draft the comment now."
        )
        kwargs = dict(
            model=self.model,
            max_tokens=2000,
            system=SYSTEM_PROMPT,
            messages=[{"role": "user", "content": user}],
            output_config={"effort": "low", "format": {"type": "json_schema", "schema": OUTPUT_SCHEMA}},
        )
        try:
            if self.use_fallbacks:
                resp = self.client.beta.messages.create(
                    betas=["server-side-fallback-2026-07-01"], fallbacks="default", **kwargs)
            else:
                resp = self.client.messages.create(**kwargs)
        except anthropic.RateLimitError as exc:
            log.warning("Claude rate limited: %s", exc)
            return None
        except anthropic.APIStatusError as exc:
            log.error("Claude API error %s: %s", exc.status_code, exc.message)
            return None
        except anthropic.APIConnectionError as exc:
            log.error("Claude connection error: %s", exc)
            return None

        if resp.stop_reason == "refusal":
            log.info("Claude declined to draft for %r", title)
            return None
        if resp.stop_reason == "max_tokens":
            log.warning("Claude draft truncated (max_tokens)")
            return None
        text = next((b.text for b in resp.content if getattr(b, "type", "") == "text"), "")
        try:
            data = json.loads(text)
        except (json.JSONDecodeError, TypeError):
            log.warning("Claude returned non-JSON output")
            return None
        if not isinstance(data, dict) or data.get("skip") or not str(data.get("comment", "")).strip():
            log.info("Claude skipped video %r: %s", title, (data or {}).get("skip_reason") if isinstance(data, dict) else "")
            return None
        grounded = [str(g) for g in data.get("grounded_on", []) if isinstance(g, str)]
        return LLMDraft(text=str(data["comment"]).strip(), grounded_on=grounded, model=self.model)
