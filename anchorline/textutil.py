"""Text cleaning and the quote check that makes every trade reason verifiable."""
from __future__ import annotations

import hashlib
import re
import unicodedata

from bs4 import BeautifulSoup

_TRANS = str.maketrans({
    "‘": "'", "’": "'", "“": '"', "”": '"',
    "‐": "-", "‑": "-", "‒": "-", "–": "-", "—": "-", "−": "-",
    " ": " ", " ": " ", " ": " ", "…": "...",
})


def html_to_text(html: str | None) -> str:
    if not html:
        return ""
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "noscript"]):
        tag.decompose()
    text = soup.get_text(" ")
    return re.sub(r"\s+", " ", text).strip()


def normalize(s: str) -> str:
    s = unicodedata.normalize("NFKC", s or "").translate(_TRANS).lower()
    return re.sub(r"\s+", " ", s).strip()


def quote_in_text(quote: str, text: str, min_len: int = 25) -> bool:
    """True only if the quote is a verbatim (whitespace/typography-insensitive) span of the text."""
    q = normalize(quote).strip(" \"'")
    if q.endswith("."):
        q = q[:-1]
    if len(q) < min_len or "..." in q:
        return False
    return q in normalize(text)


def content_hash(*parts: str) -> str:
    return hashlib.sha256("|".join(normalize(p) for p in parts).encode()).hexdigest()


def truncate(s: str, n: int) -> str:
    return s if len(s) <= n else s[:n] + " [...]"
