"""Duplicate and near-duplicate detection for discovered videos.

Exact duplicates are blocked by the ``uq_video_per_channel`` constraint.
Near duplicates (re-uploads, mirrored clips, "part 1 / part 2" spam with the
same title) are detected with a normalised title fingerprint.
"""
from __future__ import annotations

import hashlib
import re
import unicodedata

_STOP = {
    "a", "an", "the", "and", "or", "of", "in", "on", "for", "to", "with", "is", "are", "how", "what",
    "why", "this", "that", "your", "you", "my", "full", "video", "official", "new", "hd", "4k",
    "part", "episode", "ep", "shorts", "short",
}
_EMOJI_RE = re.compile(r"[^\w\s]", flags=re.UNICODE)
_NUM_RE = re.compile(r"\b\d+\b")


def normalise_title(title: str) -> str:
    t = unicodedata.normalize("NFKC", title or "").lower()
    t = re.sub(r"#\w+", " ", t)          # hashtags
    t = re.sub(r"\[[^\]]*\]|\([^)]*\)", " ", t)  # bracketed qualifiers e.g. (Official Video)
    t = _EMOJI_RE.sub(" ", t)
    t = _NUM_RE.sub(" ", t)
    tokens = [w for w in t.split() if w not in _STOP and len(w) > 1]
    return " ".join(sorted(set(tokens)))


def title_fingerprint(title: str) -> str:
    norm = normalise_title(title)
    if not norm:
        return ""
    return hashlib.sha1(norm.encode("utf-8")).hexdigest()[:16]


def jaccard(a: set, b: set) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def shingles(text: str, k: int = 3) -> set[str]:
    words = re.findall(r"\w+", (text or "").lower())
    if len(words) < k:
        return {" ".join(words)} if words else set()
    return {" ".join(words[i:i + k]) for i in range(len(words) - k + 1)}


def text_similarity(a: str, b: str) -> float:
    """Shingle-Jaccard similarity in [0, 1] (used for comment de-duplication)."""
    return jaccard(shingles(a), shingles(b))
