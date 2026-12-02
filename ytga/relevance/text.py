"""Lightweight text processing for relevance scoring (no heavy ML dependencies).

Provides tokenisation with light stemming, multi-word concept matching and a
small TF-IDF vectoriser for cosine similarity between a channel profile and
a video. This gives a semantic-ish signal that goes beyond exact keywords.
"""
from __future__ import annotations

import math
import re
import unicodedata
from collections import Counter

STOPWORDS = frozenset(
    """a about above after again against all am an and any are as at be because been before being below between both
    but by can could did do does doing down during each few for from further had has have having he her here hers
    him his how i if in into is it its itself just me more most my no nor not now of off on once only or other our
    ours out over own same she should so some such than that the their theirs them then there these they this those
    through to too under until up very was we were what when where which while who whom why will with would you your
    yours video videos watch channel subscribe like share official full new latest best top part episode ep hd 4k
    shorts short vs amp http https www com youtube""".split()
)

_TOKEN_RE = re.compile(r"[a-z0-9]+(?:[+#][a-z0-9+#]*)?|[ऀ-ॿ]+", re.UNICODE)


def normalise(text: str) -> str:
    return unicodedata.normalize("NFKC", text or "").lower()


def stem(word: str) -> str:
    """Very small suffix stripper — enough to match 'festivals'/'festival', 'automating'/'automate'."""
    if len(word) <= 3 or not word.isascii():
        return word
    for suf in ("ational", "ization", "ations", "ation", "ments", "ment", "ings", "ing", "ies", "ers", "ed", "es", "s"):
        if word.endswith(suf) and len(word) - len(suf) >= 3:
            base = word[: -len(suf)]
            if suf == "ies":
                base += "y"
            return base
    return word


def tokens(text: str, keep_stopwords: bool = False) -> list[str]:
    toks = _TOKEN_RE.findall(normalise(text))
    return [stem(t) for t in toks if keep_stopwords or (t not in STOPWORDS and len(t) > 1)]


def phrase_tokens(phrase: str) -> tuple[str, ...]:
    return tuple(stem(t) for t in _TOKEN_RE.findall(normalise(phrase)))


def contains_phrase(text_tokens: list[str], phrase: tuple[str, ...]) -> bool:
    if not phrase:
        return False
    n = len(phrase)
    if n == 1:
        return phrase[0] in text_tokens
    first = phrase[0]
    for i, t in enumerate(text_tokens):
        if t == first and tuple(text_tokens[i:i + n]) == phrase:
            return True
    return False


def find_terms(text: str, terms: list[str]) -> list[str]:
    """Return which of ``terms`` (single or multi-word) occur in ``text``."""
    toks = tokens(text, keep_stopwords=True)
    hits = []
    for term in terms:
        if contains_phrase(toks, phrase_tokens(term)):
            hits.append(term)
    return hits


class TfidfModel:
    """Minimal TF-IDF with sublinear tf and smoothed idf, fitted on a small corpus."""

    def __init__(self, documents: list[list[str]]):
        self.n_docs = max(1, len(documents))
        df: Counter = Counter()
        for doc in documents:
            df.update(set(doc))
        self.idf = {t: math.log((1 + self.n_docs) / (1 + c)) + 1.0 for t, c in df.items()}
        self._default_idf = math.log(1 + self.n_docs) + 1.0

    def vector(self, doc: list[str]) -> dict[str, float]:
        tf = Counter(doc)
        vec = {t: (1 + math.log(c)) * self.idf.get(t, self._default_idf) for t, c in tf.items()}
        norm = math.sqrt(sum(v * v for v in vec.values())) or 1.0
        return {t: v / norm for t, v in vec.items()}

    @staticmethod
    def cosine(a: dict[str, float], b: dict[str, float]) -> float:
        if len(a) > len(b):
            a, b = b, a
        return sum(v * b.get(t, 0.0) for t, v in a.items())


def caps_ratio(text: str) -> float:
    letters = [c for c in text if c.isalpha() and c.isascii()]
    if len(letters) < 8:
        return 0.0
    return sum(c.isupper() for c in letters) / len(letters)


def has_devanagari(text: str) -> bool:
    return any("ऀ" <= c <= "ॿ" for c in text or "")
