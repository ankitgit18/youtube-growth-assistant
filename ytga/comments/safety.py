"""Policy checks applied to every suggested and edited comment.

These guard against spam patterns and fabricated content:
* URLs or self-promotion in the body (a reviewer-approved resource URL is
  attached separately and only where the channel allows it)
* first-person experience claims the channel cannot back up
* numbers / statistics that do not appear in the video itself
* length, shouting and repeated-character spam
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

URL_RE = re.compile(r"(https?://|www\.)\S+|\b[a-z0-9\-]+\.(com|net|org|io|in|ly|be|gg|co)\b(/\S*)?", re.I)

PROMO_PATTERNS = [
    r"\bsubscribe\b", r"\bcheck out my\b", r"\bvisit my\b", r"\bmy channel\b", r"\bsub ?4 ?sub\b",
    r"\bfollow me\b", r"\bclick (the )?link\b", r"\blink in (my )?bio\b", r"\bpromo code\b", r"\bdiscount\b",
    r"\bfree giveaway\b", r"\bwatch my\b", r"\bon my channel\b",
]
EXPERIENCE_PATTERNS = [
    r"\bI (once|recently)? ?(tried|visited|went|used|built|experienced|saw|celebrated|grew up)\b",
    r"\bwhen I (was|visited|went|tried)\b", r"\bin my experience\b", r"\bI remember\b", r"\bmy (grandmother|grandfather|family|friend|team|company)\b",
    r"\bI've (been|seen|used|tried|visited)\b", r"\bpersonally,? I\b", r"\bas an? (engineer|developer|historian|expert)\b",
]
NUMBER_RE = re.compile(r"\b\d[\d,\.]*%?")

MIN_LEN, MAX_LEN = 30, 600


@dataclass
class SafetyResult:
    ok: bool
    problems: list[str] = field(default_factory=list)


def check_comment(text: str, source_text: str = "", allow_numbers_from_source: bool = True) -> SafetyResult:
    problems: list[str] = []
    t = (text or "").strip()
    if len(t) < MIN_LEN:
        problems.append(f"too short (< {MIN_LEN} characters)")
    if len(t) > MAX_LEN:
        problems.append(f"too long (> {MAX_LEN} characters)")
    if URL_RE.search(t):
        problems.append("contains a URL — use the separate resource URL field instead")
    for pat in PROMO_PATTERNS:
        if re.search(pat, t, re.I):
            problems.append(f"self-promotional phrase ({pat.strip(chr(92) + 'b')})")
            break
    for pat in EXPERIENCE_PATTERNS:
        if re.search(pat, t, re.I):
            problems.append("claims a personal experience that cannot be verified")
            break
    if allow_numbers_from_source:
        src = source_text or ""
        for num in NUMBER_RE.findall(t):
            if num.rstrip(".,") not in src:
                problems.append(f"number '{num}' does not appear in the video — possible fabricated fact")
                break
    letters = [c for c in t if c.isalpha()]
    if letters and sum(c.isupper() for c in letters) / len(letters) > 0.5 and len(letters) > 15:
        problems.append("mostly upper-case")
    if re.search(r"(.)\1{5,}", t):
        problems.append("repeated characters")
    if t.count("#") > 2:
        problems.append("too many hashtags")
    return SafetyResult(ok=not problems, problems=problems)


def strip_urls(text: str) -> str:
    return re.sub(r"\s{2,}", " ", URL_RE.sub("", text or "")).strip()
