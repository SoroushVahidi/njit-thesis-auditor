"""Heuristic check for body-text double-spacing in layout-aware PDF pages.

Conservative rule (P023). Checks whether ordinary body-text paragraphs appear
to be double-spaced as required by NJIT thesis/dissertation formatting guidelines.

Guideline basis:
  - Thesis and Dissertation Formatting Guidelines (WIP).docx: body text must be
    double-spaced.
  - Self-Self Assessment Sheet.pdf: explicit double-spacing checklist item.

Pages excluded:
  - Pages with named front-matter headings (ABSTRACT, APPROVAL PAGE, BIOGRAPHICAL
    SKETCH, ACKNOWLEDGEMENTS, TABLE OF CONTENTS, LIST OF TABLES, LIST OF FIGURES).
  - REFERENCES, BIBLIOGRAPHY, WORKS CITED pages.

Lines excluded per page:
  - Lines in the top/bottom 15% margin zones (running headers, page numbers,
    footnotes near the page boundary).
  - Named front-matter heading lines.
  - Page-number candidates.
  - Figure/table caption lines.
  - Bullet or list item lines. Check internal wraps in sequentially numbered
    lists separately from the prose vote.
  - Lines shorter than 30 characters or with low alpha density.

Heuristic thresholds:
  - Line spacing = distance between top-of-bbox of consecutive body-text lines,
    which approximates baseline-to-baseline spacing.
  - Ratio = line_spacing / estimated_body_font_size.
  - For double-spacing at 12pt: ratio ≈ 2.0–2.4 → passes.
  - For single-spacing at 12pt: ratio ≈ 1.0–1.2 → fails.
  - Suspicious threshold: ratio < 1.55 (strong evidence of under-spacing, per task
    specification).
  - Paragraph-break gap (ratio > 4.0): pair skipped; not consecutive body lines.
  - Emit one warning per page when ALL three conditions hold:
      1. Suspicious gap count  ≥ MIN_SUSPICIOUS_GAP_COUNT (8)
      2. Suspicious fraction   ≥ MIN_SUSPICIOUS_FRACTION  (0.60, i.e. majority)
      3. Median ratio          < DOUBLE_SPACING_RATIO_THRESHOLD (1.55)
  - Minimum 7 qualifying body lines on the page before checking.
  - Calibrated on 4 EF review PDFs: 0 findings on the cleanest (4th review);
    some findings on earlier drafts that may correspond to tables, code blocks,
    or legitimately under-spaced list content.
"""

from __future__ import annotations

import re
from itertools import pairwise
from statistics import median

from njit_auditor.models import AuditFinding, Severity
from njit_auditor.pdf_models import BBox, PdfDocument, PdfPage, PdfTextLine, format_bbox_detail
from njit_auditor.rules.pdf_captions import detect_caption_lines
from njit_auditor.rules.pdf_headings import (
    find_body_start_page as pdf_headings_find_body_start_page,
)
from njit_auditor.rules.pdf_margins import LEFT_MARGIN_PT, RIGHT_MARGIN_PT
from njit_auditor.rules.pdf_page_numbers import (
    PAGE_NUM_RE,
    TOP_BOTTOM_ZONE_RATIO,
    _int_to_roman_lower,
)
from njit_auditor.rules.pdf_references_citations_structural import (
    references_section_page_numbers,
)
from njit_auditor.rules.pdf_table_regions import (
    TABLE_RULE_TOP_GAP_PT,
    line_in_table,
    table_regions,
)

# Import from utils instead of pdf_headings to break circular dependency
from njit_auditor.utils.pdf_structural_headings import (
    EXPECTED_HEADINGS,
    normalize_heading_text,
)

DOUBLE_SPACING_RATIO_THRESHOLD = 1.55
PARAGRAPH_BREAK_RATIO = 4.0
FALLBACK_FONT_SIZE_PT = 12.0
MIN_SUSPICIOUS_GAP_COUNT = 8
MIN_SUSPICIOUS_FRACTION = 0.60
MIN_BODY_LINES_FOR_CHECK = 7
MIN_GAPS_FOR_CHECK = 5
MIN_LINE_TEXT_LEN = 30
MIN_ALPHA_RATIO = 0.45
MIN_ALPHA_COUNT = 15

# Table-region detection: a text line that follows a table caption with a row
# pitch (top-to-top distance) at or below this multiple of the body font size
# is treated as a table row and excluded from body-spacing measurement. The
# limit sits just above the single-spacing band so tightly packed table rows
# are captured while genuinely double-spaced body prose (ratio ≈ 2.0) ends the
# table region instead of being swallowed by it.
_TABLE_ROW_PITCH_RATIO = 1.7
# Tolerance for treating a line as "below" a caption despite tiny bbox overlap.
_CAPTION_OVERLAP_TOL_PT = 2.0
_CAPTION_FIRST_ROW_MAX_GAP_PT = 36.0

_ALL_NAMED_HEADINGS = frozenset(EXPECTED_HEADINGS)

TOC_LIKE_HEADINGS = frozenset({
    "TABLE OF CONTENTS",
    "LIST OF TABLES",
    "LIST OF FIGURES",
})
REFERENCES_LIKE_HEADINGS = frozenset({
    "REFERENCES",
    "BIBLIOGRAPHY",
    "WORKS CITED",
})

CAPTION_PREFIX_RE = re.compile(
    r"^(figure|table)\s*[\divxlcdm]+(?:[.-][\divxlcdm]+)*[.:)]?(?:\s+|(?=[A-Za-z]))",
    re.IGNORECASE,
)
BULLET_PREFIX_RE = re.compile(r"^\s*(?:[-*•]|\d+[.)]|[a-zA-Z][.)])\s*")

# Bare "Figure N" / "Fig. N" anchor with nothing else on the line. Some PDFs
# (LaTeX output with a wide caption-number/text gap) split a figure caption's
# label from its description text into separate extracted line objects on the
# same visual row. A line consisting of *only* this label never occurs in
# ordinary body prose (a body sentence that references a figure always has
# more words on the same line), so it is a safe, narrow anchor for locating a
# figure-caption region without the fuller prose-vs-caption disambiguation
# that whole-sentence caption detection needs.
FIGURE_LABEL_ANCHOR_RE = re.compile(
    r"^(?:figure|fig\.)\s*[0-9ivxlcdm]+(?:[.\-][0-9ivxlcdm]+)*[.:)]?\s*$",
    re.IGNORECASE,
)
# Lines sharing a top-of-bbox within this tolerance are treated as the same
# visual row (split fragments of one caption line, not consecutive lines).
_ROW_Y_TOLERANCE_PT = 1.0


def _normalized_heading(line: PdfTextLine) -> str:
    return normalize_heading_text(line.text).upper()


def _page_has_heading_in(page: PdfPage, headings: frozenset[str]) -> bool:
    for block in page.text_blocks:
        for line in block.lines:
            if _normalized_heading(line) in headings:
                return True
    return False


def _is_page_number_line(line: PdfTextLine, page_height: float) -> bool:
    clean = " ".join(line.text.strip().split())
    if not clean or not PAGE_NUM_RE.match(clean):
        return False
    top_limit = page_height * TOP_BOTTOM_ZONE_RATIO
    bottom_limit = page_height * (1.0 - TOP_BOTTOM_ZONE_RATIO)
    return line.bbox.y1 <= top_limit or line.bbox.y0 >= bottom_limit


def _is_body_text_line(line: PdfTextLine, page_height: float) -> bool:
    """Return True if line looks like an ordinary body-text line.

    Lines in the top/bottom 15% margin zones are excluded to avoid counting
    running headers, footnotes, and page-number regions.
    """
    top_limit = page_height * TOP_BOTTOM_ZONE_RATIO
    bottom_limit = page_height * (1.0 - TOP_BOTTOM_ZONE_RATIO)
    if line.bbox.y0 < top_limit or line.bbox.y0 > bottom_limit:
        return False
    if _normalized_heading(line) in _ALL_NAMED_HEADINGS:
        return False
    if _is_page_number_line(line, page_height):
        return False
    clean = " ".join(line.text.strip().split())
    if len(clean) < MIN_LINE_TEXT_LEN:
        return False
    if CAPTION_PREFIX_RE.match(clean):
        return False
    if BULLET_PREFIX_RE.match(clean):
        return False
    alpha_count = sum(ch.isalpha() for ch in clean)
    if alpha_count < MIN_ALPHA_COUNT:
        return False
    if alpha_count / max(len(clean), 1) < MIN_ALPHA_RATIO:
        return False
    return True


def _estimate_font_size(lines: list[PdfTextLine]) -> float:
    """Estimate body font size from span sizes on body-text lines."""
    sizes: list[float] = []
    for line in lines:
        for span in line.spans:
            if span.size is not None and span.size > 0:
                sizes.append(span.size)
    if not sizes:
        return FALLBACK_FONT_SIZE_PT
    return median(sizes)


def _table_caption_bboxes_by_page(pdf_doc: PdfDocument) -> dict[int, list[BBox]]:
    """Return table-caption line bboxes keyed by page number.

    Only real table captions (``Table N ...``) are used to anchor table-region
    detection; figure captions and List-of-* entries are ignored here.
    """
    result: dict[int, list[BBox]] = {}
    for caption in detect_caption_lines(pdf_doc):
        if caption.caption_type != "table" or caption.bbox is None:
            continue
        result.setdefault(caption.page_number, []).append(caption.bbox)
    return result


def _table_band_ranges(
    caption_bboxes: list[BBox],
    all_lines: list[PdfTextLine],
    font_size: float,
    *,
    row_pitch_ratio: float = _TABLE_ROW_PITCH_RATIO,
    structural_regions: tuple[BBox, ...] = (),
) -> list[tuple[float, float]]:
    """Return vertical (y0, y1) bands covering table captions and their rows.

    Each band starts at a table caption and extends downward across the
    contiguous run of tightly packed rows (single-spacing-like pitch), stopping
    at the first line whose pitch indicates ordinary (double-spaced) body text.
    Lines whose vertical center falls inside any band are table content and must
    not be measured as body text.
    """
    if not caption_bboxes:
        return []
    pitch_limit = max(font_size, 1.0) * row_pitch_ratio
    ordered = sorted(all_lines, key=lambda ln: (ln.bbox.y0, ln.bbox.x0))
    bands: list[tuple[float, float]] = []
    for caption_bbox in caption_bboxes:
        if any(
            0 <= region.y0 - caption_bbox.y1 <= TABLE_RULE_TOP_GAP_PT
            and region.x0 < caption_bbox.x1 and region.x1 > caption_bbox.x0
            for region in structural_regions
        ):
            continue
        band_bottom = caption_bbox.y1
        prev_top = caption_bbox.y1
        for line in ordered:
            if line.bbox.y0 < caption_bbox.y1 - _CAPTION_OVERLAP_TOL_PT:
                continue  # at or above the caption line itself
            pitch = line.bbox.y0 - prev_top
            if pitch <= 0:
                # Cell on the same row (side-by-side) — part of the table row.
                band_bottom = max(band_bottom, line.bbox.y1)
                continue
            if (
                pitch > pitch_limit
                and prev_top == caption_bbox.y1
                and pitch <= _CAPTION_FIRST_ROW_MAX_GAP_PT
            ):
                band_bottom = max(band_bottom, line.bbox.y1)
                prev_top = line.bbox.y0
                continue
            if pitch > pitch_limit:
                break  # ordinary body spacing resumed — table region ended
            band_bottom = max(band_bottom, line.bbox.y1)
            prev_top = line.bbox.y0
        bands.append((caption_bbox.y0, band_bottom))
    return bands


def _numbered_item_rows(lines: list[PdfTextLine]) -> list[PdfTextLine]:
    """Rejoin a script fragment only when its remaining text returns to the baseline."""
    rows: list[PdfTextLine] = []
    for line in sorted(lines, key=lambda item: (item.bbox.y0, item.bbox.x0)):
        if rows and rows[-1].spans and len(line.spans) > 1:
            prev = rows[-1]
            size = prev.spans[0].size
            script = line.spans[0]
            if (
                size and script.size and script.size < size
                and prev.baseline_y is not None
                and prev.bbox.x0 < line.bbox.x0 < prev.bbox.x1 < line.bbox.x1
                and line.bbox.y0 < prev.bbox.y1
                and any(
                    s.size == size and s.baseline_y is not None
                    and abs(s.baseline_y - prev.baseline_y) <= _ROW_Y_TOLERANCE_PT
                    for s in line.spans
                )
            ):
                rows[-1] = prev.model_copy(update={
                    "text": prev.text + line.text,
                    "spans": prev.spans + line.spans,
                    "bbox": prev.bbox.model_copy(update={
                        "x1": line.bbox.x1, "y1": max(line.bbox.y1, prev.bbox.y1),
                    }),
                })
                continue
        rows.append(line)
    return rows


def _numbered_item_wraps(page: PdfPage, lines: list[PdfTextLine]) -> list[AuditFinding]:
    """Check an internal wrap after consecutive items confirm a numbered body list."""
    rows = _numbered_item_rows(lines)
    findings = []
    for i, intro in enumerate(rows):
        if not intro.text.rstrip().endswith(":") or intro.baseline_y is None or not intro.spans:
            continue
        size = intro.spans[0].size
        if not size or size <= 0:
            continue
        previous_y = intro.baseline_y
        marker_right: float | None = None
        j = i + 1
        roman = j < len(rows) and rows[j].text.startswith("(")
        items = 0
        pending = []
        while j < len(rows):
            opening = rows[j]
            number = items + 1
            marker = f"({_int_to_roman_lower(number)})" if roman else f"{number}."
            spans = opening.spans
            count = 3 if roman else 1
            if (
                len(spans) <= count or "".join(s.text for s in spans[:count]) != marker
                or spans[count].bold or spans[count].size != size or spans[0].size != size
                or opening.baseline_y is None
                or not size <= opening.baseline_y - previous_y <= PARAGRAPH_BREAK_RATIO * size
                or not _is_body_text_line(
                    opening.model_copy(update={"text": opening.text[len(marker):]}), page.height,
                )
            ):
                break
            right = spans[count - 1].bbox.x1
            if marker_right is not None and abs(right - marker_right) > _ROW_Y_TOLERANCE_PT:
                break
            items += 1
            j += 1
            marker_right = right
            previous_y = opening.baseline_y
            if opening.text.rstrip().endswith((".", "!", "?")):
                continue
            # A wrap either hangs under the text or returns to the body margin.
            if j == len(rows):
                break
            lower = rows[j]
            if (
                lower.baseline_y is None or not lower.spans
                or lower.spans[0].size != size or lower.spans[0].bold
                or not lower.text.lstrip()[:1].islower() or CAPTION_PREFIX_RE.match(lower.text)
                or BULLET_PREFIX_RE.match(lower.text)
                or abs(opening.bbox.x1 - (page.width - RIGHT_MARGIN_PT)) > _ROW_Y_TOLERANCE_PT
                or all(abs(lower.bbox.x0 - x) > _ROW_Y_TOLERANCE_PT
                       for x in (LEFT_MARGIN_PT, spans[count].bbox.x0))
            ):
                break
            pitch = lower.baseline_y - opening.baseline_y
            if abs(pitch - 2 * size) <= _ROW_Y_TOLERANCE_PT:
                pending.append(_numbered_item_finding(page, opening, lower, pitch, size))
            if not lower.text.rstrip().endswith((".", "!", "?")):
                break
            previous_y = lower.baseline_y
            j += 1
        # A lone ordinal could be a label or heading. Require a sequence.
        if items >= 2:
            findings.extend(pending)
    return findings


def _numbered_item_finding(
    page: PdfPage, opening: PdfTextLine, lower: PdfTextLine, pitch: float, size: float,
) -> AuditFinding:
    box = BBox(
        x0=min(opening.bbox.x0, lower.bbox.x0), y0=opening.bbox.y0,
        x1=max(opening.bbox.x1, lower.bbox.x1), y1=lower.bbox.y1,
    )
    return AuditFinding(
        rule_id="P023", page=page.page_number, severity=Severity.WARNING,
        message="The wrapped lines within this numbered item appear double-spaced.",
        details={
            "issue_type": "numbered_item_not_single_spaced",
            "bbox": format_bbox_detail(box),
            "line_pitch_pt": f"{pitch:.2f}",
            "font_size_pt": f"{size:.2f}",
            "suggested_fix": (
                "Single-space the lines within this numbered item. "
                "Keep the spacing between items."
            ),
        },
    )


def _line_in_bands(line: PdfTextLine, bands: list[tuple[float, float]]) -> bool:
    center_y = (line.bbox.y0 + line.bbox.y1) / 2.0
    return any(y0 <= center_y <= y1 for y0, y1 in bands)


def _group_into_rows(
    lines: list[PdfTextLine], *, by_baseline: bool = False,
) -> list[list[PdfTextLine]]:
    """Group lines sharing a top-of-bbox or measured baseline into one visual row.

    Handles PDFs whose text extraction splits one visual line (e.g. a figure
    label and its caption text, separated by a wide LaTeX-inserted gap) into
    multiple line objects at the same y-position.
    """
    def position(line: PdfTextLine) -> float:
        if by_baseline and line.baseline_y is not None:
            return line.baseline_y
        return line.bbox.y0

    ordered = sorted(lines, key=lambda ln: (position(ln), ln.bbox.x0))
    rows: list[list[PdfTextLine]] = []
    for line in ordered:
        if rows and abs(position(line) - position(rows[-1][0])) <= _ROW_Y_TOLERANCE_PT:
            rows[-1].append(line)
        else:
            rows.append([line])
    return rows


def _figure_caption_band_ranges(
    all_lines: list[PdfTextLine],
    font_size: float,
) -> list[tuple[float, float]]:
    """Return vertical (y0, y1) bands covering figure captions/descriptions.

    Each band starts at a row whose leftmost line is a bare figure-label
    anchor (see ``FIGURE_LABEL_ANCHOR_RE``) and extends downward across the
    contiguous run of tightly packed rows -- the caption's own description
    text -- stopping at the first row whose pitch indicates ordinary
    (double-spaced) body text has resumed. Figure captions/descriptions are
    conventionally single-spaced even in an otherwise double-spaced document,
    so this text must not be measured as ordinary body prose.
    """
    if not all_lines:
        return []
    pitch_limit = max(font_size, 1.0) * _TABLE_ROW_PITCH_RATIO
    rows = _group_into_rows(all_lines)
    bands: list[tuple[float, float]] = []
    row_index = 0
    while row_index < len(rows):
        row = rows[row_index]
        anchor_line = min(row, key=lambda ln: ln.bbox.x0)
        clean = " ".join(anchor_line.text.strip().split())
        if not (
            FIGURE_LABEL_ANCHOR_RE.match(clean)
            or (CAPTION_PREFIX_RE.match(clean) and clean.casefold().startswith("figure"))
        ):
            row_index += 1
            continue
        band_top = min(ln.bbox.y0 for ln in row)
        band_bottom = max(ln.bbox.y1 for ln in row)
        prev_top = band_top
        next_index = row_index + 1
        while next_index < len(rows):
            next_row = rows[next_index]
            next_top = min(ln.bbox.y0 for ln in next_row)
            pitch = next_top - prev_top
            if pitch > pitch_limit:
                break
            band_bottom = max(band_bottom, max(ln.bbox.y1 for ln in next_row))
            prev_top = next_top
            next_index += 1
        bands.append((band_top, band_bottom))
        row_index = next_index
    return bands


def _bullet_block_band_ranges(
    all_lines: list[PdfTextLine],
    font_size: float,
) -> list[tuple[float, float]]:
    """Return vertical bands covering bullet/list items and wrapped lines.

    P023 measures ordinary dissertation prose. Bullet items may be single-spaced
    internally, so once a bullet marker anchors a row, contiguous single-spaced
    continuation rows belong to that list item rather than to body prose.
    """
    if not all_lines:
        return []
    pitch_limit = max(font_size, 1.0) * _TABLE_ROW_PITCH_RATIO
    rows = _group_into_rows(all_lines)
    bands: list[tuple[float, float]] = []
    row_index = 0
    while row_index < len(rows):
        row = rows[row_index]
        leftmost = min(row, key=lambda ln: ln.bbox.x0)
        clean = " ".join(leftmost.text.strip().split())
        if not BULLET_PREFIX_RE.match(clean):
            row_index += 1
            continue
        band_top = min(ln.bbox.y0 for ln in row)
        band_bottom = max(ln.bbox.y1 for ln in row)
        prev_top = band_top
        next_index = row_index + 1
        while next_index < len(rows):
            next_row = rows[next_index]
            next_top = min(ln.bbox.y0 for ln in next_row)
            pitch = next_top - prev_top
            if pitch > pitch_limit:
                break
            band_bottom = max(band_bottom, max(ln.bbox.y1 for ln in next_row))
            prev_top = next_top
            next_index += 1
        bands.append((band_top, band_bottom))
        row_index = next_index
    return bands


def _bullet_opening_row(row: list[PdfTextLine]) -> PdfTextLine | None:
    """Rejoin a short inline label and its prose only on a common baseline."""
    if len(row) == 1:
        return row[0]
    if len(row) != 2:
        return None
    label, prose = sorted(row, key=lambda line: line.bbox.x0)
    if (
        len(label.spans) < 2
        or label.spans[0].text.strip() != "•" or not prose.spans
        or not label.spans[1].size or label.spans[1].size != prose.spans[0].size
        or label.baseline_y is None or label.baseline_y != prose.baseline_y
        or not 0 <= prose.bbox.x0 - label.bbox.x1 <= label.bbox.height + _ROW_Y_TOLERANCE_PT
        or BULLET_PREFIX_RE.match(prose.text)
    ):
        return None
    if not label.text.rstrip().endswith(":"):
        # A period can also end a sentence in a separate column. Require a
        # bold lead followed by regular prose before joining these runs.
        lead = [span for span in label.spans[1:] if span.text.strip()]
        if (
            not label.text.rstrip().endswith(".") or not lead
            or not all(span.bold for span in lead)
            or not any(c.isalpha() for c in label.text)
            or not any(c.isalpha() for c in prose.text)
            or not prose.spans[0].font or prose.spans[0].bold or prose.spans[0].extracted_bold
        ):
            return None
    return label.model_copy(update={
        "text": label.text + " " + prose.text,
        "bbox": label.bbox.model_copy(update={"x1": prose.bbox.x1}),
        "spans": label.spans + prose.spans,
    })


def _wrapped_bullets(
    page: PdfPage, lines: list[PdfTextLine], excluded: set[int],
) -> list[AuditFinding]:
    """Measure a hanging wrap from its own marker, never the gap between items."""
    findings = []
    for row, following in pairwise(_group_into_rows(lines)):
        if any(id(line) in excluded for line in row):
            continue
        first = _bullet_opening_row(row)
        if (first is None or len(first.spans) < 2 or first.spans[0].text.strip() != "•"
                or len(first.text) < MIN_LINE_TEXT_LEN):
            continue
        start = first.spans[1]
        size = start.size
        if not size or size <= 0 or first.baseline_y is None or start.bbox.x0 <= first.bbox.x0:
            continue
        # A wrapped line may itself be split into several same-baseline runs.
        lower = min(following, key=lambda line: line.bbox.x0)
        if (
            not lower.spans or lower.baseline_y is None or lower.spans[0].size != size
            or abs(lower.bbox.x0 - start.bbox.x0) > _ROW_Y_TOLERANCE_PT
            or BULLET_PREFIX_RE.match(lower.text) or CAPTION_PREFIX_RE.match(lower.text)
            or PAGE_NUM_RE.match(lower.text) or any(id(line) in excluded for line in following)
        ):
            continue
        pitch = lower.baseline_y - first.baseline_y
        if abs(pitch - 2 * size) > _ROW_Y_TOLERANCE_PT:
            continue
        box = BBox(
            x0=first.bbox.x0, y0=first.bbox.y0, x1=first.bbox.x1,
            y1=max(line.bbox.y1 for line in following),
        )
        findings.append(AuditFinding(
            rule_id="P023", page=page.page_number, severity=Severity.WARNING,
            message="The wrapped lines within this bullet item appear double-spaced.",
            details={
                "issue_type": "bullet_item_not_single_spaced",
                "bbox": format_bbox_detail(box),
                "line_pitch_pt": f"{pitch:.2f}",
                "font_size_pt": f"{size:.2f}",
                "suggested_fix": (
                    "Single-space the lines within this bullet item. "
                    "Keep the spacing between separate items."
                ),
            },
        ))
    return findings


def _run_in_paragraph_gaps(
    page: PdfPage, lines: list[PdfTextLine], excluded: set[int],
) -> list[AuditFinding]:
    """Compare space before a run-in paragraph to the pitch on each side."""
    findings = []
    rows = _group_into_rows(lines, by_baseline=True)
    for index in range(2, len(rows) - 1):
        above, previous, row, below = rows[index - 2:index + 2]
        if len(row) < 2 or any(len(r) != 1 for r in (above, previous, below)):
            continue
        upper, end, lower = above[0], previous[0], below[0]
        *lead, tail = sorted(row, key=lambda line: line.bbox.x0)
        first = lead[0]
        label = " ".join(line.text.strip() for line in lead)
        if (
            not label[:1].isupper() or CAPTION_PREFIX_RE.match(label)
            or FIGURE_LABEL_ANCHOR_RE.match(label)
            or re.fullmatch(r"Table\s+\d+(?:\.\d+)*", label, re.I)
        ):
            continue
        if not all(line.spans and all(s.bold for s in line.spans) for line in lead):
            continue
        if any(id(line) in excluded for line in (upper, end, *row, lower)):
            continue
        if not end.text.rstrip().endswith((".", "!", "?")):
            continue
        if not (_is_body_text_line(upper, page.height) and _is_body_text_line(lower, page.height)):
            continue
        if len(tail.text.strip()) < MIN_LINE_TEXT_LEN or BULLET_PREFIX_RE.match(tail.text):
            continue
        if any(not line.spans or line.spans[0].bold for line in (upper, end, tail, lower)):
            continue
        size = first.spans[0].size
        baseline = first.baseline_y
        if (
            not size or size <= 0 or baseline is None or upper.baseline_y is None
            or end.baseline_y is None or lower.baseline_y is None
            or any(line.spans[0].size != size for line in (upper, end, *row, lower))
        ):
            continue
        # A separated heading, list marker or second column is not a lead-in.
        if any(line.baseline_y is None or abs(line.baseline_y - baseline) > _ROW_Y_TOLERANCE_PT
               for line in row):
            continue
        if any(not 0 <= b.bbox.x0 - a.bbox.x1 <= 2 * size for a, b in pairwise([*lead, tail])):
            continue
        if any(abs(line.bbox.x0 - first.bbox.x0) > _ROW_Y_TOLERANCE_PT
               for line in (upper, end, lower)):
            continue
        if abs(upper.bbox.x1 - tail.bbox.x1) > _ROW_Y_TOLERANCE_PT:
            continue
        pitch = end.baseline_y - upper.baseline_y
        if (
            abs(pitch - 2 * size) > _ROW_Y_TOLERANCE_PT
            or abs(lower.baseline_y - baseline - pitch) > _ROW_Y_TOLERANCE_PT
        ):
            continue
        gap = baseline - end.baseline_y
        # Require room for at least one additional text height. Keep the
        # ordinary body-spacing exclusion for disconnected paragraph groups.
        if not pitch + size <= gap <= PARAGRAPH_BREAK_RATIO * size:
            continue
        if any(box.y0 < first.bbox.y0 and box.y1 > end.bbox.y1 for box in (
            *page.horizontal_rules, *(g.bbox for g in page.graphic_blocks),
            *(g.bbox for g in page.vector_graphics),
        )):
            continue
        box = first.bbox.model_copy(update={"x1": lead[-1].bbox.x1})
        findings.append(AuditFinding(
            rule_id="P023", page=page.page_number, severity=Severity.WARNING,
            message="There appears to be extra space before this run-in paragraph.",
            details={
                "issue_type": "extra_space_before_run_in_paragraph",
                "bbox": format_bbox_detail(box),
                "body_pitch_pt": f"{pitch:.1f}",
                "preceding_baseline_gap_pt": f"{gap:.1f}",
                "suggested_fix": (
                    "Remove the extra space before this paragraph. Keep the surrounding "
                    "body text double-spaced."
                ),
            },
        ))
    return findings


def check_pdf_body_spacing(pdf_doc: PdfDocument) -> list[AuditFinding]:
    """Check numbered list wraps independently from P023 body text spacing.

    Check hanging bullet wraps and extra space before run-in paragraphs independently.
    One prose finding per affected page. Requires strong evidence: ≥ 8 suspicious gaps,
    ≥ 60% of measured pairs suspicious, AND median ratio < 1.55. No body text
    is included in the finding message or details.
    """
    findings: list[AuditFinding] = []

    # Skip all pages that precede the first CHAPTER/APPENDIX heading. These are
    # front-matter pages (biographical sketch, publication lists, TOC continuation
    # pages, etc.) that are legitimately single-spaced or tightly formatted.
    body_start = pdf_headings_find_body_start_page(pdf_doc)

    # Exclude the entire References/Bibliography section, including continuation
    # pages that do not repeat the heading. Reference-entry spacing has its own
    # dedicated check (P064) and must not be mislabeled as "body text not
    # double-spaced".
    references_pages = references_section_page_numbers(pdf_doc)

    # Anchor table regions from their captions so table cell text and tightly
    # packed table rows are not measured as ordinary body text.
    table_caption_bboxes = _table_caption_bboxes_by_page(pdf_doc)

    for page in pdf_doc.pages:
        if body_start is not None and page.page_number < body_start:
            continue
        if page.page_number in references_pages:
            continue
        if _page_has_heading_in(page, TOC_LIKE_HEADINGS):
            continue
        if _page_has_heading_in(page, REFERENCES_LIKE_HEADINGS):
            continue
        if _page_has_heading_in(page, _ALL_NAMED_HEADINGS):
            continue

        all_lines: list[PdfTextLine] = []
        for block in page.text_blocks:
            all_lines.extend(block.lines)

        page_font_size = _estimate_font_size(all_lines) if all_lines else FALLBACK_FONT_SIZE_PT
        regions = table_regions(page)
        table_bands = _table_band_ranges(
            table_caption_bboxes.get(page.page_number, []),
            all_lines,
            page_font_size,
            structural_regions=tuple(regions),
        )
        figure_bands = _figure_caption_band_ranges(all_lines, page_font_size)
        if body_start is not None and any(line.text.rstrip().endswith(":") for line in all_lines):
            # Preserve excluded rows as boundaries so a list cannot bridge a table.
            candidates = [
                line.model_copy(update={"spans": []}) if (
                    line_in_table(line, regions) or _line_in_bands(line, table_bands)
                    or _line_in_bands(line, figure_bands)
                ) else line
                for line in all_lines
            ]
            findings.extend(_numbered_item_wraps(page, candidates))
        bullet_bands = _bullet_block_band_ranges(all_lines, page_font_size)
        if bullet_bands or body_start is not None:
            excluded = {
                id(line) for line in all_lines
                if line_in_table(line, regions) or _line_in_bands(line, table_bands)
                or _line_in_bands(line, figure_bands)
            }
            if bullet_bands:
                findings.extend(_wrapped_bullets(page, all_lines, excluded))
            if body_start is not None:
                excluded.update(
                    id(line) for line in all_lines if _line_in_bands(line, bullet_bands)
                )
                findings.extend(_run_in_paragraph_gaps(page, all_lines, excluded))

        body_lines = [
            line
            for line in all_lines
            if _is_body_text_line(line, page.height)
            and not line_in_table(line, regions)
            and not _line_in_bands(line, table_bands)
            and not _line_in_bands(line, figure_bands)
            and not _line_in_bands(line, bullet_bands)
        ]
        # Only warn when actual body-text lines remain to be measured. If all
        # tight spacing lives inside a table or figure-caption region,
        # body_lines is now too small and the page is skipped rather than
        # mislabeled.
        if len(body_lines) < MIN_BODY_LINES_FOR_CHECK:
            continue

        body_lines.sort(key=lambda ln: (ln.bbox.y0, ln.bbox.x0))
        font_size = _estimate_font_size(body_lines)

        spacings: list[float] = []
        for upper, lower in zip(body_lines, body_lines[1:]):
            line_spacing = lower.bbox.y0 - upper.bbox.y0
            if line_spacing <= 0:
                continue
            ratio = line_spacing / font_size
            if ratio > PARAGRAPH_BREAK_RATIO:
                continue
            spacings.append(line_spacing)

        if len(spacings) < MIN_GAPS_FOR_CHECK:
            continue

        median_spacing = median(spacings)
        median_ratio = median_spacing / font_size
        suspicious_count = sum(
            1 for s in spacings if (s / font_size) < DOUBLE_SPACING_RATIO_THRESHOLD
        )
        suspicious_fraction = suspicious_count / len(spacings)

        if median_ratio >= DOUBLE_SPACING_RATIO_THRESHOLD:
            continue
        if suspicious_count < MIN_SUSPICIOUS_GAP_COUNT:
            continue
        if suspicious_fraction < MIN_SUSPICIOUS_FRACTION:
            continue

        measured_bbox = _union_bbox(body_lines)

        details = {
            "page_number": str(page.page_number),
            "issue_type": "possible_body_text_not_double_spaced",
            "median_body_gap_pt": f"{median_spacing:.1f}",
            "estimated_body_font_size_pt": f"{font_size:.1f}",
            "gap_to_font_ratio": f"{median_ratio:.2f}",
            "affected_gap_count": str(suspicious_count),
            "measured_body_line_count": str(len(body_lines)),
            "measured_gap_count": str(len(spacings)),
            "confidence": "medium",
            "suggested_fix": (
                "Ensure body text paragraphs use double line spacing "
                "(\\setstretch{2} or \\doublespacing in LaTeX, "
                "or 'Double' in word processor line spacing settings)."
            ),
        }
        if measured_bbox is not None:
            # Highlight the measured body-text region (table regions are already
            # excluded) so the evidence points at the lines that were measured
            # rather than only showing the original page.
            details["bbox"] = format_bbox_detail(measured_bbox)

        findings.append(
            AuditFinding(
                rule_id="P023",
                severity=Severity.WARNING,
                page=page.page_number,
                message=(
                    f"Body text on page {page.page_number} appears to be under-spaced "
                    f"(median line spacing {median_spacing:.1f}pt, "
                    f"ratio {median_ratio:.2f}× font size). "
                    f"NJIT requires double-spaced body text."
                ),
                details=details,
            )
        )

    return findings


def _union_bbox(lines: list[PdfTextLine]) -> BBox | None:
    if not lines:
        return None
    return BBox(
        x0=min(line.bbox.x0 for line in lines),
        y0=min(line.bbox.y0 for line in lines),
        x1=max(line.bbox.x1 for line in lines),
        y1=max(line.bbox.y1 for line in lines),
    )
