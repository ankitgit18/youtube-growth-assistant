"""Template-based contextual comment generation."""
from __future__ import annotations

import hashlib
import random
import re
from dataclasses import dataclass, field
from pathlib import Path

import yaml
from pydantic import BaseModel, Field

from ..relevance.text import find_terms, phrase_tokens, tokens


class Template(BaseModel):
    id: str
    text: str
    requires: list[str] = Field(default_factory=list)


class TemplateSet(BaseModel):
    templates: list[Template]
    questions: dict[str, list[str]] = Field(default_factory=dict)


class TemplatesFile(BaseModel):
    template_sets: dict[str, TemplateSet]


def load_templates(path: Path) -> TemplatesFile:
    with Path(path).open("r", encoding="utf-8") as fh:
        return TemplatesFile.model_validate(yaml.safe_load(fh) or {})


@dataclass
class VideoContext:
    """Facts drawn from the actual video, used to ground a comment."""

    video_id: str
    title: str
    description: str
    focus: str | None
    aspect: str | None
    topics: list[str] = field(default_factory=list)  # channel topics matched, most relevant first

    @property
    def source_text(self) -> str:
        return f"{self.title}\n{self.description}"


_SMALL_WORDS = {"of", "in", "on", "and", "the", "to", "for", "a", "an", "vs"}


def display_term(term: str) -> str:
    """Casing for use mid-sentence.

    The configured vocabulary is the source of truth: proper nouns are written
    capitalised in channels.yaml (``Diwali``, ``Python``). All-lowercase terms are
    common nouns and stay lowercase, except short acronyms (``ai`` -> ``AI``).
    Video titles are not used for casing because they are usually Title Case.
    """
    if any(c.isupper() for c in term):
        return term
    words = []
    for w in term.split():
        if (len(w) <= 3 and w.isalpha() and w not in _SMALL_WORDS) or "/" in w:
            words.append(w.upper())
        else:
            words.append(w)
    return " ".join(words)


def _rank(term: str, title_tokens: list[str], generic_stems: set[str]) -> tuple:
    stems = phrase_tokens(term)
    generic = bool(stems) and set(stems) <= generic_stems
    proper = any(c.isupper() for c in term)
    try:
        pos = title_tokens.index(stems[0]) if stems else 999
    except ValueError:
        pos = 999
    return (generic, -len(term.split()), not proper, pos, -len(term))


def build_context(video_id: str, title: str, description: str, topic_terms: dict[str, list[str]],
                  matched_topics: dict[str, list[str]] | None = None) -> VideoContext:
    """Pick the most specific concept from the title as focus, a different one from the
    description as aspect, and order topics so the focus topic comes first."""
    all_terms: list[str] = []
    term_topic: dict[str, str] = {}
    for topic, terms in topic_terms.items():
        for t in [topic, *terms]:
            if t.lower() not in term_topic:
                term_topic[t.lower()] = topic
                all_terms.append(t)
    generic = {st for topic in topic_terms for st in phrase_tokens(topic)} | {"india", "indian", "video"}

    t_toks = tokens(title, keep_stopwords=True)
    d_toks = tokens(description, keep_stopwords=True)
    title_hits = sorted(find_terms(title, all_terms), key=lambda t: _rank(t, t_toks, generic))
    desc_hits = sorted(find_terms(description, all_terms), key=lambda t: _rank(t, d_toks, generic))
    focus_term = title_hits[0] if title_hits else (desc_hits[0] if desc_hits else None)
    focus = display_term(focus_term) if focus_term else None
    aspect = None
    if focus_term:
        fstems = set(phrase_tokens(focus_term))
        for t in desc_hits:
            if not (set(phrase_tokens(t)) & fstems) and not set(phrase_tokens(t)) <= generic:
                aspect = display_term(t)
                break
    matched = matched_topics or {}
    topics = sorted(matched.keys(), key=lambda k: -len(matched[k]))
    if focus_term:
        ft = term_topic.get(focus_term.lower())
        if ft:
            topics = [ft] + [t for t in topics if t != ft]
    return VideoContext(video_id, title, description, focus, aspect, topics)


class TemplateCommentGenerator:
    def __init__(self, templates: TemplatesFile):
        self.templates = templates

    def candidates(self, template_set: str, ctx: VideoContext, avoid_ids: set[str] | None = None) -> list[tuple[str, str]]:
        """Return rendered (template_id, text) candidates in a per-video deterministic random order."""
        if not ctx.focus:
            return []
        ts = self.templates.template_sets.get(template_set) or self.templates.template_sets.get("default")
        if ts is None:
            return []
        seed = int(hashlib.sha256(ctx.video_id.encode()).hexdigest()[:8], 16)
        rng = random.Random(seed)
        questions = self._questions(ts, ctx)
        rng.shuffle(questions)
        tpls = [t for t in ts.templates if all(getattr(ctx, r, None) for r in t.requires)]
        rng.shuffle(tpls)
        # templates used recently go last rather than being excluded outright
        avoid_ids = avoid_ids or set()
        tpls.sort(key=lambda t: t.id in avoid_ids)
        out = []
        for i, t in enumerate(tpls):
            q = questions[i % len(questions)] if questions else ""
            out.append((t.id, self.render(t.text, ctx, q)))
        return out

    @staticmethod
    def _questions(ts: TemplateSet, ctx: VideoContext) -> list[str]:
        # Use the question bank of the focus topic; fall back to the next matched topic, then defaults.
        for topic in ctx.topics:
            if ts.questions.get(topic):
                return list(ts.questions[topic])
        return list(ts.questions.get("_default", []))

    @staticmethod
    def render(text: str, ctx: VideoContext, question: str) -> str:
        q = question.replace("{focus}", ctx.focus or "this")
        q_lower = q[:1].lower() + q[1:] if q else ""
        out = (text.replace("{focus}", ctx.focus or "this")
                   .replace("{aspect}", ctx.aspect or "")
                   .replace("{question_lower}", q_lower)
                   .replace("{question}", q))
        return re.sub(r"\s{2,}", " ", out).strip()
