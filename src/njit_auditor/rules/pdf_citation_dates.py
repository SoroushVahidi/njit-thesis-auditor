"""Identify a repeated publication year in a narrowly recognizable citation."""

from __future__ import annotations

import re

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
    r"\b(?:(?:article|art\.?)\s+[a-z]?\d{1,12}|"
    r"\d{1,4}(?:\s*,\s*\d{1,4}|\s*\(\s*\d{1,4}\s*\))?)"
    r"\s+\(\s*(19\d{2}|20\d{2})\s*\)(?=\s*[,.;]|\s*$)",
    re.IGNORECASE,
)


def repeated_publication_date_row(rows: list[str]) -> int | None:
    """Return the row of a second same-year ACM-style publication date.

    Only a period-delimited year at the end of an author list establishes the
    first date. Same-year strings in titles, links and identifiers are not
    evidence. A second candidate must follow the title and a volume, issue,
    or article number. Dates with month or day precision can carry distinct
    information. Leave those dates and other citation styles to the reviewer.
    """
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
        year = match[1]
        earlier = tail[:match.start()]
        if (
            year != first[1]
            or not re.search(r"\w{2,}[.!?]\s+[^\W\d_]", earlier)
            or len(_NAME_WORD.findall(earlier)) < 5
            or _DISTINCT_DATE_CONTEXT.search(re.split(r"[.;]\s+", earlier)[-1])
        ):
            continue
        position = first.end() + match.start(1)
        boundary = 0
        for index, row in enumerate(normalized):
            boundary += len(row) + 1
            if position < boundary:
                return index
    return None
