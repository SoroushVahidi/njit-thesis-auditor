"""Conservative Biographical Sketch publication/presentation year-ordering check (P067).

Partial heuristic PDF coverage for Q027:
  - Q027: are publications/presentations listed from most recent to oldest?

Biographical Sketch and a separately labeled presentation list on its immediate
continuation. Does not quote publication titles, venue names,
author names, DOI strings, URL strings, or any biographical prose. Findings contain
only structural metadata and year integers explicitly allowed by the P067 scope doc.
"""

from __future__ import annotations

import re
from itertools import pairwise
from statistics import median

import njit_auditor.rules.pdf_biosketch_publication_layout as layout
from njit_auditor.models import AuditFinding, Severity
from njit_auditor.pdf_models import BBox, PdfDocument, PdfPage, PdfTextLine, format_bbox_detail
from njit_auditor.rules.pdf_biosketch_degree_ordering import (
    _YEAR_RE,
    _find_biosketch_page_and_heading_y,
)
from njit_auditor.rules.pdf_biosketch_publication_layout import (
    _PUBLICATION_HEADING_KEYS,
    _group_paragraphs,
    _has_hanging_indent,
    _is_usable_line,
    _letters_key,
    _publication_section_rows,
    _rows_for_page,
    _split_entries,
)
from njit_auditor.rules.pdf_headings import normalize_heading_text

_PUBLICATION_SECTION_LABELS = frozenset(
    {
        "PUBLICATIONS",
        "PRESENTATIONS",
        "PUBLICATIONS AND PRESENTATIONS",
        "PAPERS",
        "ARTICLES",
        "CONFERENCE PRESENTATIONS",
    }
)
_DOI_OR_URL_RE = re.compile(r"(doi\s*:|https?://|www\.)", re.IGNORECASE)

_MIN_COMPARABLE_ENTRIES = 3
_INVERSION_TOLERANCE_YEARS = 1
_SINGLE_LINE_MIN_CHARS = 45
_SINGLE_LINE_MAX_CHARS = 220
_SINGLE_LINE_MIN_ALPHA = 20
_MULTI_COLUMN_X_SPREAD_PT = 160.0


def _sorted_lines(page: PdfPage) -> list[PdfTextLine]:
    lines = [line for block in page.text_blocks for line in block.lines]
    return sorted(lines, key=lambda line: (line.bbox.y0, line.bbox.x0))


def _collapse_text(text: str) -> str:
    return " ".join(text.strip().split())


def _is_publication_section_heading(text: str) -> bool:
    return normalize_heading_text(text).upper() in _PUBLICATION_SECTION_LABELS


def _is_stop_heading(text: str) -> bool:
    cleaned = normalize_heading_text(text)
    if not cleaned:
        return False
    upper = cleaned.upper()
    if upper in _PUBLICATION_SECTION_LABELS:
        return False
    if any(ch.isdigit() for ch in cleaned):
        return False
    if any(ch in cleaned for ch in ",.;:()"):
        return False
    if len(cleaned) > 36:
        return False
    if upper == cleaned:
        return True
    words = cleaned.split()
    return 1 <= len(words) <= 4 and all(word[:1].isupper() for word in words)


def _find_publication_zone(
    page: PdfPage, heading_bottom_y: float
) -> tuple[float, float | None] | None:
    zone_start_y: float | None = None
    zone_end_y: float | None = None
    for line in _sorted_lines(page):
        if line.bbox.y0 <= heading_bottom_y + 2:
            continue
        cleaned = _collapse_text(line.text)
        if zone_start_y is None:
            if _is_publication_section_heading(cleaned):
                zone_start_y = line.bbox.y1
            continue
        if _is_stop_heading(cleaned):
            zone_end_y = line.bbox.y0
            break
    if zone_start_y is None:
        return None
    return zone_start_y, zone_end_y


def _zone_lines(
    page: PdfPage, zone_start_y: float, zone_end_y: float | None
) -> list[PdfTextLine]:
    lines: list[PdfTextLine] = []
    for line in _sorted_lines(page):
        if line.bbox.y0 <= zone_start_y + 2:
            continue
        if zone_end_y is not None and line.bbox.y0 >= zone_end_y:
            continue
        if _is_stop_heading(line.text):
            continue
        if _is_usable_line(line):
            lines.append(line)
    return lines


def _unique_years_from_text(text: str) -> list[int]:
    return sorted({int(year) for year in _YEAR_RE.findall(text)})


def _looks_like_single_line_citation(line: PdfTextLine) -> bool:
    cleaned = _collapse_text(line.text)
    if len(cleaned) < _SINGLE_LINE_MIN_CHARS or len(cleaned) > _SINGLE_LINE_MAX_CHARS:
        return False
    if _DOI_OR_URL_RE.search(cleaned):
        return False
    if len(_unique_years_from_text(cleaned)) != 1:
        return False
    alpha_count = sum(ch.isalpha() for ch in cleaned)
    if alpha_count < _SINGLE_LINE_MIN_ALPHA:
        return False
    punctuation_count = sum(ch in ",.;:()" for ch in cleaned)
    return punctuation_count >= 2


def _is_candidate_block(block: list[PdfTextLine]) -> bool:
    if not block:
        return False
    joined = " ".join(_collapse_text(line.text) for line in block)
    if _DOI_OR_URL_RE.search(joined):
        return False
    if len(block) == 1:
        return _looks_like_single_line_citation(block[0])
    return _has_hanging_indent(block)


def _representative_year(block: list[PdfTextLine]) -> int | None:
    years = _unique_years_from_text(" ".join(line.text for line in block))
    if len(years) != 1:
        return None
    return years[0]


def _has_suspected_multi_column_layout(blocks: list[list[PdfTextLine]]) -> bool:
    if len(blocks) < 2:
        return False
    first_line_x0s = [block[0].bbox.x0 for block in blocks if block]
    if len(first_line_x0s) < 2:
        return False
    return max(first_line_x0s) - min(first_line_x0s) > _MULTI_COLUMN_X_SPREAD_PT


def _inversions(years: list[int]) -> list[int]:
    if len(years) < _MIN_COMPARABLE_ENTRIES:
        return []
    return [
        i for i, (earlier, later) in enumerate(pairwise(years))
        if later > earlier + _INVERSION_TOLERANCE_YEARS
    ]


def _presentation_entries(
    page: PdfPage, heading: PdfTextLine,
) -> list[list[PdfTextLine]]:
    """Require independent extraction blocks corroborated by blank lines."""
    entries = []
    pitches: list[float] = []
    for block in sorted(page.text_blocks, key=lambda b: b.bbox.y0):
        lines = sorted(
            (line for line in block.lines if line.text.strip() and line.bbox.y0 > heading.bbox.y1),
            key=lambda line: line.bbox.y0,
        )
        if not lines:
            continue
        first = lines[0]
        if first.bbox.y0 >= page.height - layout._FOOTER_ZONE_PT and layout._PAGE_NUM_RE.match(
            first.text
        ):
            continue
        if _is_stop_heading(first.text) or first.text.rstrip().endswith(":"):
            break
        if (
            len(lines) < 2 or not _is_usable_line(first)
            or not any(char in first.text for char in ",;")
            or any(abs(line.bbox.x0 - heading.bbox.x0) > layout._FLUSH_TOLERANCE_PT
                   for line in lines)
            or any(_DOI_OR_URL_RE.search(line.text) for line in lines)
            or _representative_year(lines) is None
        ):
            return []
        for upper, lower in pairwise(lines):
            pitch = lower.bbox.y0 - upper.bbox.y0
            size = max((span.size or 0 for span in upper.spans), default=0)
            if not 0 < pitch <= layout.WITHIN_ENTRY_MAX_PITCH_RATIO * size:
                return []
            pitches.append(pitch)
        entries.append(lines)
    if not pitches:
        return []
    blank = layout.BLANK_LINE_MIN_PITCH_RATIO * median(pitches)
    if any(right[0].bbox.y0 - left[-1].bbox.y0 < blank for left, right in pairwise(entries)):
        return []
    return entries


def _continued_presentations(
    first: PdfPage, heading_bottom_y: float, page: PdfPage,
) -> list[AuditFinding]:
    """Keep the new presentation sequence separate from preceding publications."""
    if (
        (page.original_page_number or page.page_number)
        != (first.original_page_number or first.page_number) + 1
        or page.page_rotation or page.is_visually_landscape
    ):
        return []
    labels = [
        key for row in layout._rows_for_page(first)
        if row.y0 > heading_bottom_y
        and (key := layout._letters_key(row.text)) in layout._PUBLICATION_HEADING_KEYS
    ]
    if (
        len(labels) != 2 or labels[1] != "PUBLICATIONS"
        or labels[0] not in {"PUBLICATIONSANDPRESENTATIONS", "PRESENTATIONSANDPUBLICATIONS"}
    ):
        return []
    headings = [
        line for line in _sorted_lines(page)
        if line.spans and all(span.bold for span in line.spans) and not _YEAR_RE.search(line.text)
        and not layout._PAGE_NUM_RE.match(line.text)
    ]
    if len(headings) != 1 or headings[0].text.strip().rstrip(":").upper() != "PRESENTATIONS":
        return []
    heading = headings[0]
    entries = _presentation_entries(page, heading)
    years = [year for entry in entries if (year := _representative_year(entry)) is not None]
    inversions = _inversions(years)
    if not inversions:
        return []
    index = inversions[0]
    boxes = [format_bbox_detail(heading.bbox)]
    for entry in entries[index:index + 2]:
        box = BBox(
            x0=min(line.bbox.x0 for line in entry), y0=entry[0].bbox.y0,
            x1=max(line.bbox.x1 for line in entry), y1=entry[-1].bbox.y1,
        )
        boxes.append(format_bbox_detail(box))
    return [AuditFinding(
        rule_id="P067", severity=Severity.WARNING, page=page.page_number,
        message="List the presentations in the Biographical Sketch from most recent to oldest.",
        details={
            "issue_type": "biosketch_publication_order_suspicious",
            "entry_candidate_count": str(len(entries)),
            "comparable_entry_count": str(len(years)),
            "first_entry_year": str(years[0]),
            "last_entry_year": str(years[-1]),
            "inversion_count": str(len(inversions)),
            "first_inversion_index": str(index),
            "expected_order": "descending",
            "confidence": "high" if len(years) >= 4 else "medium",
            "triage_tier": "medium",
            "source_q_rule_ids": "Q027",
            "bbox": boxes[0],
            "highlight_bboxes": " | ".join(boxes),
        },
    )]


def check_pdf_biosketch_publication_ordering(
    pdf_document: PdfDocument,
) -> list[AuditFinding]:
    """Emit a P067 warning when Bio Sketch publications are not most-recent-first."""
    result = _find_biosketch_page_and_heading_y(pdf_document)
    if result is None:
        return []

    page, heading_bottom_y = result
    findings = _initial_page_order(page, heading_bottom_y)
    following = next(
        (p for p in pdf_document.pages if p.page_number == page.page_number + 1), None,
    )
    if following is not None:
        findings.extend(_continued_presentations(page, heading_bottom_y, following))
    return findings


def _initial_page_order(page: PdfPage, heading_bottom_y: float) -> list[AuditFinding]:
    if not page.text_blocks:
        return []

    zone = _find_publication_zone(page, heading_bottom_y)
    if zone is not None:
        lines = _zone_lines(page, *zone)
        findings = _check_blocks(page, _group_paragraphs(lines))
        if findings:
            return findings

    # A short date-only tail is not usable as a standalone citation line.
    # Keep it inside a visually delimited hanging entry instead of losing it
    # during line filtering. Use the layout check's section and row boundaries.
    headings = [
        row for row in _rows_for_page(page)
        if row.y0 > heading_bottom_y and _letters_key(row.text) in _PUBLICATION_HEADING_KEYS
    ]
    if len(headings) != 1:
        return []
    rows = _publication_section_rows(page, heading_bottom_y)
    entries, method = _split_entries(rows)
    if method != "hanging_indent" or any(_is_stop_heading(row.text) for row in rows):
        return []
    blocks = [
        [
            PdfTextLine(
                text=row.text, bbox=BBox(x0=row.x0, y0=row.y0, x1=row.x1, y1=row.y1)
            )
            for row in entry
        ]
        for entry in entries
    ]
    if any(not _is_usable_line(block[0]) or not _has_hanging_indent(block) for block in blocks):
        return []
    return _check_blocks(page, blocks, locate=True)


def _block_box(lines: list[PdfTextLine]) -> str:
    return format_bbox_detail((
        min(line.bbox.x0 for line in lines), min(line.bbox.y0 for line in lines),
        max(line.bbox.x1 for line in lines), max(line.bbox.y1 for line in lines),
    ))


def _check_blocks(
    page: PdfPage, blocks: list[list[PdfTextLine]], *, locate: bool = False,
) -> list[AuditFinding]:
    candidate_blocks = [block for block in blocks if _is_candidate_block(block)]
    if _has_suspected_multi_column_layout(candidate_blocks):
        return []

    comparable_years: list[int] = []
    comparable_blocks = []
    for block in candidate_blocks:
        year = _representative_year(block)
        if year is not None:
            comparable_years.append(year)
            comparable_blocks.append(block)

    inversions = _inversions(comparable_years)
    if not inversions:
        return []
    inversion_count = len(inversions)
    first_inversion_index = inversions[0]

    location = {}
    if locate:
        pair = comparable_blocks[first_inversion_index:first_inversion_index + 2]
        location["bbox"] = _block_box([line for block in pair for line in block])
        location["highlight_bboxes"] = " | ".join(_block_box(block) for block in pair)
    confidence = "high" if len(comparable_years) >= 4 else "medium"
    return [
        AuditFinding(
            rule_id="P067",
            severity=Severity.WARNING,
            page=page.page_number,
            message=(
                "Biographical Sketch publication/presentation entries may not be listed in "
                "most-recent-first order. NJIT guidelines require reverse "
                "chronological ordering."
            ),
            details={
                **location,
                "issue_type": "biosketch_publication_order_suspicious",
                "entry_candidate_count": str(len(candidate_blocks)),
                "comparable_entry_count": str(len(comparable_years)),
                "first_entry_year": str(comparable_years[0]),
                "last_entry_year": str(comparable_years[-1]),
                "inversion_count": str(inversion_count),
                "first_inversion_index": str(first_inversion_index),
                "expected_order": "descending",
                "confidence": confidence,
                "triage_tier": "medium",
                "source_q_rule_ids": "Q027",
            },
        )
    ]
