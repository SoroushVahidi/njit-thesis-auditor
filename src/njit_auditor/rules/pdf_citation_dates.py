"""Identify a repeated publication year in a narrowly recognizable citation."""

from __future__ import annotations

import calendar
import re
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date

from njit_auditor.pdf_layout import open_pdf_source
from njit_auditor.pdf_models import BBox, PdfDocument, PdfPage, format_bbox_detail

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
_MONTH = (
    r"(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|"
    r"Jul(?:y)?|Aug(?:ust)?|Sept?(?:ember)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)\.?"
)
_VENUE_DATE = re.compile(
    r"\b(?:(?:article|art\.?)\s+[a-z]{0,8}\d{1,12}(?:\.\d+)?|"
    r"\d{1,4}(?:\s*,\s*\d{1,4}|\s*\(\s*\d{1,4}\s*\))?)"
    rf"\s+(?P<date>\(\s*(?:{_MONTH}\s+)?"
    r"(?P<year>19\d{2}|20\d{2})\s*\))(?=\s*[,.;]|\s+\d+[–—-]\d+\b|\s*$)",
    re.IGNORECASE,
)
_MONTH_DATE = re.compile(
    rf"(?P<date>\(\s*{_MONTH}\s+(?P<year>19\d{{2}}|20\d{{2}})\s*\))", re.I
)
_PUBLISHER_LOCATION = re.compile(
    r"\.\s+[^.,;:]*\b(?:association|press|publishing|publishers|society|foundation)\b"
    r"[^.,;:]*,(?:\s+[^.,;:]+,)+\s*$", re.I,
)
_JOURNAL_NAME = re.compile(r"\.\s+(?:journal|transactions) (?:of|on) [^.,;:()]+\s+$", re.I)
_DAY_DATE = re.compile(
    rf"(?P<date>\((?P<month>{_MONTH}) (?P<day>\d{{1,2}}), (?P<year>19\d{{2}}|20\d{{2}})\))",
    re.I,
)
_MONTH_PREFIXES = "jan feb mar apr may jun jul aug sep oct nov dec".split()
_DAY_EVENT = re.compile(
    r"\b(?:conference|symposium|workshop|proceedings|meeting|congress|presented|"
    r"submitted|modified|downloaded|visited|viewed|accepted)\b", re.I,
)
_PREPRINT_HISTORY = re.compile(
    r"\bpreprint\b[^.!?]*\.\s+[^.!?]*\bunder (?:peer )?review\b[^.!?]*\.\s*$", re.I,
)
_PERIODICAL_NUMBER = re.compile(
    r"\b(?:\d{1,4}, \d{1,4}|article [a-z]{0,8}\d{1,12}(?:\.\d+)?) $", re.I,
)
_RETRIEVAL = re.compile(rf"^Retrieved {_MONTH} \d{{1,2}}, (?:19|20)\d{{2}} from ", re.I)
_TITLE_BOUNDARY = re.compile(r"\w{2,}[”’\"]?[.!?][”’\"]?\s+[^\W\d_]")
_YEAR_AFTER_ACCESS = re.compile(
    r"\. (?:Accessed|Retrieved) (?P<access>\d{4}-\d{2}-\d{2})\. "
    r"(?P<date>\((?P<year>19\d{2}|20\d{2})\))\. ", re.I,
)


def _joined_identifier(source: str) -> str:
    # A justified PDF can separate URL punctuation, wrap a path segment
    # or split a numeric DOI suffix. Only rejoin inside the source field.
    source = re.sub(r" ?([:/-]) ?", r"\1", source.replace(" . ", "."))
    return re.sub(r"(?<=\.) (?=\d)| (?=\w+/)", "", source)


def _publication_day(match: re.Match[str], before: str, after: str) -> bool:
    """Require a numbered periodical or a separate publication field with source evidence."""
    month = _MONTH_PREFIXES.index(match["month"][:3].casefold()) + 1
    if not 1 <= int(match["day"]) <= calendar.monthrange(int(match["year"]), month)[1]:
        return False
    if any(pattern.search(before) for pattern in (_IDENTIFIER, _DISTINCT_DATE_CONTEXT, _DAY_EVENT)):
        return False
    # A preprint followed by a separate submission status describes two
    # events. Their years can coincide without repeating one publication date.
    if _PREPRINT_HISTORY.search(before):
        return False
    has_source = _TITLE_BOUNDARY.search(before) is not None
    if _PERIODICAL_NUMBER.search(before):
        return has_source and bool(re.match(r", \d+[–—-]\d+\b|\. (?:doi:|https?://)", after, re.I))
    if not before.rstrip().endswith("."):
        return False
    if after == ".":
        return has_source and bool(re.search(r"\bpreprint, version \d+\. $", before, re.I))
    if not after.startswith(". "):
        return False
    # A bare date and URL after the title could be an access date. Require a
    # separate source field or an independently labelled retrieval date.
    source, retrievals = _RETRIEVAL.subn("", after[2:])
    if not has_source and not retrievals:
        return False
    if re.fullmatch(r"arXiv: \d{4}\.\d{4,5}(?:v\d+)?\.?", source, re.I):
        return True
    return _IDENTIFIER.fullmatch(_joined_identifier(source)) is not None


def _venue_dates(tail: str, original: str) -> Iterator[re.Match[str]]:
    yield from _VENUE_DATE.finditer(tail)
    # Without volume/issue evidence, distinguish a publisher's imprint from
    # the date of the conference itself. Require a location and a page range.
    for match in _MONTH_DATE.finditer(tail):
        before = tail[:match.start()]
        after = original[match.end():]
        if (
            ". In " in before
            and _PUBLISHER_LOCATION.search(before)
            and re.match(r",\s+\d+[–—-]\d+\b", after)
        ):
            yield match
        elif (
            _JOURNAL_NAME.search(before)
            and after.startswith(". ")
            and _IDENTIFIER.fullmatch(after[2:])
        ):
            # An unnumbered journal citation must end with a source identifier.
            yield match


def _publication_dates(tail: str, original: str) -> Iterator[re.Match[str]]:
    for match in _venue_dates(tail, original):
        if _TITLE_BOUNDARY.search(tail[:match.start()]):
            yield match
    # Online works may have a full date after the title without a journal name.
    for match in _DAY_DATE.finditer(tail):
        if _publication_day(match, original[:match.start()], original[match.end():]):
            yield match
    # A complete access note can precede a separate publication field.
    # Require a later access year so its own year is never the target.
    for match in _YEAR_AFTER_ACCESS.finditer(original):
        before = original[:match.start()]
        if any(p.search(before) for p in (_IDENTIFIER, _DISTINCT_DATE_CONTEXT, _DAY_EVENT)):
            continue
        try:
            accessed = date.fromisoformat(match["access"])
        except ValueError:
            continue
        source = _joined_identifier(original[match.end():])
        if accessed.year > int(match["year"]) and re.fullmatch(r"https?://\S+", source, re.I):
            yield match


@dataclass(frozen=True)
class RepeatedDate:
    date: str
    fragments: tuple[tuple[int, str], ...]
    after_access_note: bool = False

    def correction(self) -> str:
        if self.after_access_note:
            return (f"Keep {self.date} after the authors. "
                    "Remove only the repeated year in parentheses. Keep the access date.")
        if "," in self.date:
            return (f"Keep {self.date} once after the authors. "
                    "Remove the duplicate. Keep any access date.")
        if " " in self.date:
            month, year = self.date.rsplit(" ", 1)
            return (f"Add {month} before {year} after the authors. "
                    "Remove the duplicate date from the venue details.")
        return (f"Keep {self.date} after the authors. "
                "Remove the second publication date from the venue details.")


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
    authors = authors.removesuffix(" et al")
    # An alias in parentheses and a surname particle before an apostrophe
    # are both compatible with an otherwise ordinary author list.
    authors = re.sub(r"\(([A-Z][^\W\d_]+)\)", r"\1", authors)
    authors = re.sub(r"\b[dDlL][’'](?=[A-Z])", "", authors)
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
    original = joined[first.end():]
    tail = _IDENTIFIER.sub(lambda match: " " * len(match[0]), original)
    for match in _publication_dates(tail, original):
        year = match["year"]
        earlier = tail[:match.start()]
        if (
            year != first[1]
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
        return RepeatedDate(
            match["date"][1:-1].strip(), tuple(fragments),
            after_access_note="access" in match.groupdict(),
        )
    return None


def repeated_publication_date_row(rows: list[str]) -> int | None:
    date = repeated_publication_date(rows)
    return date.fragments[-1][0] if date else None

def date_highlights(
    document: PdfDocument, page: PdfPage, fragments: list[tuple[BBox, str]],
) -> dict[str, str]:
    """Resolve each fragment against its own measured row and physical PDF page."""
    boxes = []
    try:
        with open_pdf_source(document.pdf_source) as source:
            index = page.original_page_index
            pdf_page = source[index if index is not None else page.page_number - 1]
            for row, text in fragments:
                hits = [rect for rect in pdf_page.search_for(text)
                        if abs(rect.y0 - row.y0) < 3 and rect.x0 >= row.x0 - 1
                        and rect.x1 <= row.x1 + 1]
                if len(hits) == 1:
                    boxes.append(format_bbox_detail(tuple(hits[0])))
    except (OSError, ValueError, RuntimeError, IndexError):
        pass
    return {"bbox": boxes[0], "highlight_bboxes": " | ".join(boxes)} if boxes else {}
