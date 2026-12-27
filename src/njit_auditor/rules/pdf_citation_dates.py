"""Identify a repeated publication year in a narrowly recognizable citation."""

from __future__ import annotations

import re
from dataclasses import dataclass

_LABEL = re.compile(r"^\s*(?:\[\d+\]|\(\d+\)|\d+[.)])\s+")
_AUTHOR_YEAR = re.compile(r"\.\s+((?:19|20)\d{2})\.\s+")
_NAME_WORD = re.compile(r"[^\W\d_]+", re.UNICODE)
_NAME_PARTICLES = frozenset({"and", "de", "del", "da", "dos", "du", "la", "le", "van", "von"})
_IDENTIFIER = re.compile(
    r"(?i)\b(?:https?://|www\.|\bdoi\s*:\s*|\b10\.\d{4,9}/)\S+"
)
_DISTINCT_DATE_CONTEXT = re.compile(
    r"(?i)\b(?:accessed|retrieved|updated|reprinted|copyright|originally published|"
    r"first published|published online|online first|revised|edition|forthcoming)\b"
)
_VENUE_DATE = re.compile(
    r"\b(?:(?:article|art\.?)\s+[a-z]?\d{1,12}(?:\.\d+)?|"
    r"\d{1,4}(?:\s*,\s*\d{1,4}|\s*\(\s*\d{1,4}\s*\))?)"
    r"\s+(?P<date>\(\s*(?:(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|"
    r"Jul(?:y)?|Aug(?:ust)?|Sept?(?:ember)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)\.?\s+)?"
    r"(?P<year>19\d{2}|20\d{2})\s*\))(?=\s*[,.;]|\s*$)",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class RepeatedDate:
    date: str
    fragments: tuple[tuple[int, str], ...]


def repeated_publication_date(rows: list[str]) -> RepeatedDate | None:
    """Locate the duplicate venue date within the original sequence of rows."""
    if not rows:
        return None
    normalized = [" ".join(row.split()) for row in rows]
    joined = " ".join(normalized)
    label = _LABEL.match(joined)
    start = label.end() if label else 0
    first = _AUTHOR_YEAR.search(joined, start, min(len(joined), start + 240))
    if first is None:
        return None
    authors = joined[start:first.start()]
    words = _NAME_WORD.findall(authors)
    if (
        not 2 <= len(words) <= 32
        or any(ch.isdigit() or ch in ':;"“”!?()' for ch in authors)
        or any(not word[0].isupper() and word.casefold() not in _NAME_PARTICLES for word in words)
        or sum(len(word) >= 2 and word[0].isupper() for word in words) < 1
    ):
        return None

    # Mask identifiers without changing line offsets. A format that explicitly
    # names a different date event requires human interpretation.
    tail = _IDENTIFIER.sub(lambda match: " " * len(match[0]), joined[first.end():])
    for match in _VENUE_DATE.finditer(tail):
        year = match["year"]
        earlier = tail[:match.start()]
        if (
            year != first[1]
            or not re.search(r"\w{2,}[.!?]\s+[^\W\d_]", earlier)
            or len(_NAME_WORD.findall(earlier)) < 5
            or _DISTINCT_DATE_CONTEXT.search(re.split(r"[.;]\s+", earlier)[-1])
        ):
            continue
        start = first.end() + match.start("date")
        stop = first.end() + match.end("date")
        fragments = []
        offset = 0
        for index, row in enumerate(normalized):
            end = offset + len(row)
            if offset < stop and start < end:
                fragments.append((index, joined[max(start, offset):min(stop, end)]))
            offset = end + 1
        return RepeatedDate(match["date"][1:-1].strip(), tuple(fragments))
    return None


def repeated_publication_date_row(rows: list[str]) -> int | None:
    date = repeated_publication_date(rows)
    return date.fragments[-1][0] if date else None
