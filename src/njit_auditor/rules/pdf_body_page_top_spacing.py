"""Detect corroborated gaps at body page boundaries (P016)."""

from __future__ import annotations

import re
from dataclasses import dataclass
from itertools import pairwise
from math import isclose, isfinite

import pymupdf

from njit_auditor.digital_commons_wrapper import page_identity
from njit_auditor.models import AuditFinding, Severity
from njit_auditor.pdf_layout import open_pdf_source
from njit_auditor.pdf_models import BBox, PdfDocument, PdfPage, PdfTextLine, format_bbox_detail
from njit_auditor.rules.pdf_captions import CAPTION_START_RE, normalize_caption_candidate_text
from njit_auditor.rules.pdf_headings import _is_bold_line, _line_centered, find_body_start_page
from njit_auditor.rules.pdf_indentation import (
    EXPECTED_NORMAL_INDENT_PT,
    _is_likely_expected_indent,
    _is_named_heading_line,
    _is_section_heading_line,
    _is_usable_paragraph_line,
)
from njit_auditor.rules.pdf_margins import (
    BOTTOM_MARGIN_OVERFLOW_TOLERANCE_PT,
    BOTTOM_MARGIN_PT,
    LEFT_MARGIN_PT,
    OVERFLOW_TOLERANCE_PT,
    RIGHT_MARGIN_PT,
    TOP_MARGIN_PT,
)
from njit_auditor.rules.pdf_page_numbers import PAGE_NUM_RE
from njit_auditor.rules.pdf_references_citations_structural import references_section_page_numbers

# Match measured positions across extraction APIs and adjacent pages.
_POSITION_TOLERANCE_PT = 1.0
_ISSUE_TYPE = "blank_line_above_continuing_body_text"


@dataclass(frozen=True)
class _ProseLine:
    line: PdfTextLine
    baseline: float
    font: str
    size: float


def _near(first: float, second: float) -> bool:
    return isclose(first, second, rel_tol=0, abs_tol=_POSITION_TOLERANCE_PT)


def _reading_order(page: PdfPage) -> list[PdfTextLine]:
    return sorted(
        (
            line
            for block in page.text_blocks
            for line in block.lines
            if line.text.strip()
            and not (
                line.bbox.y0 >= page.height - BOTTOM_MARGIN_PT
                and PAGE_NUM_RE.fullmatch(line.text.strip())
            )
        ),
        key=lambda line: (line.bbox.y0, line.bbox.x0),
    )


def _prose(line: PdfTextLine, page: PdfPage) -> _ProseLine | None:
    box = line.bbox
    baseline = line.baseline_y
    if (
        baseline is None
        or line.line_dir != (1.0, 0.0)
        or line.wmode != 0
        or not (0 <= box.x0 < box.x1 <= page.width and 0 <= box.y0 < baseline <= box.y1)
        or not _is_usable_paragraph_line(line)
        or _is_section_heading_line(line)
        or line.text.isupper()
        or any(span.bold for span in line.spans)
    ):
        return None
    # Small inline scripts can land close to the main line's origin. Use
    # the largest regular style on that baseline to identify the prose.
    styles = [
        (span.font, span.size)
        for span in line.spans
        if span.text.strip()
        and not span.italic
        and span.baseline_y is not None
        and _near(span.baseline_y, baseline)
        and span.size is not None
        and isfinite(span.size)
        and span.size > 0
    ]
    size = max((size for _, size in styles), default=0)
    fonts = {font for font, span_size in styles if span_size == size}
    if len(fonts) != 1:
        return None
    font, = fonts
    if not font:
        return None
    return _ProseLine(line, baseline, font, size)


def _opening(page: PdfPage, rows: list[PdfTextLine]) -> tuple[_ProseLine, float, float] | None:
    """Measure two consecutive line pitches in the opening prose."""
    if len(rows) < 3:
        return None
    first, second, third = (_prose(line, page) for line in rows[:3])
    if first is None or second is None or third is None:
        return None
    opening = (first, second, third)
    if any(
        (row.font, row.size) != (first.font, first.size)
        or not _near(row.line.bbox.x0, first.line.bbox.x0)
        for row in opening
    ):
        return None
    pitch = second.baseline - first.baseline
    if (
        pitch <= max(row.line.bbox.height for row in opening)
        or not _near(third.baseline - second.baseline, pitch)
        or any(left.line.bbox.y1 >= right.line.bbox.y0 for left, right in pairwise(opening))
        or any(
            box.y0 < third.line.bbox.y1 and 0 < box.y1
            for box in (*page.horizontal_rules, *(block.bbox for block in page.graphic_blocks))
        )
    ):
        return None
    return first, pitch, third.line.bbox.y1


def _ends_with_body_content(
    page: PdfPage, rows: list[PdfTextLine], first: _ProseLine, pitch: float,
) -> bool:
    last = rows[-1]
    box = last.bbox
    bottom_margin = page.height - BOTTOM_MARGIN_PT
    if (
        not (0 < box.y0 < bottom_margin and box.y0 < box.y1 <= page.height)
        or box.y1 + pitch <= bottom_margin
    ):
        return False
    caption = CAPTION_START_RE.match(normalize_caption_candidate_text(last.text))
    if caption and caption.group("label").lower() in {"figure", "fig."}:
        # An image that ends just above its caption can legitimately occupy
        # the rest of the preceding page. The caption stays with that image.
        return any(
            0 <= box.y0 - block.bbox.y1 <= pitch
            and block.bbox.x0 < box.x1 and box.x0 < block.bbox.x1
            for block in page.graphic_blocks
        )
    penultimate, final = (_prose(row, page) for row in rows[-2:])
    return (
        penultimate is not None and final is not None
        and _near(final.baseline - penultimate.baseline, pitch)
        and all(
            row.font == first.font and row.size == first.size
            and _near(row.line.bbox.x0, first.line.bbox.x0)
            for row in (penultimate, final)
        )
    )


def _reference_baseline(
    previous: PdfPage, page: PdfPage, first: _ProseLine, pitch: float,
) -> float | None:
    if (
        previous.width != page.width
        or previous.height != page.height
        or previous.page_number + 1 != page.page_number
        or page_identity(previous).original_page_index + 1
        != page_identity(page).original_page_index
        or previous.text_extraction_unavailable
        or previous.page_rotation
        or previous.is_visually_landscape
    ):
        return None
    rows = _reading_order(previous)
    if len(rows) < 2 or any(_is_named_heading_line(row) for row in rows):
        return None
    reference = _prose(rows[0], previous)
    if (
        reference is None
        or (reference.font, reference.size) != (first.font, first.size)
        or not _near(reference.line.bbox.x0, first.line.bbox.x0)
        or abs(reference.line.bbox.y0 - TOP_MARGIN_PT) > OVERFLOW_TOLERANCE_PT
        or abs(reference.line.bbox.x0 - LEFT_MARGIN_PT) > OVERFLOW_TOLERANCE_PT
        or not _near(first.baseline - reference.baseline, pitch)
        or not _ends_with_body_content(previous, rows, first, pitch)
    ):
        return None
    # The visible opening lines occupy the same body column. One em allows for
    # an ordinary wrap that ends a little short of the neighboring right edge.
    if abs(first.line.bbox.x1 - reference.line.bbox.x1) > first.size:
        return None
    return reference.baseline


def _source_confirms_blank_line(
    source: pymupdf.Document,
    page: PdfPage,
    first: _ProseLine,
    expected_baseline: float,
    opening_bottom: float,
) -> bool:
    original_index = page_identity(page).original_page_index
    if not 0 <= original_index < len(source):
        return False
    original = source[original_index]
    box = first.line.bbox
    if (
        original.rotation
        or not _near(original.rect.width, page.width)
        or not _near(original.rect.height, page.height)
    ):
        return False
    # A whitespace-only text run is omitted by layout extraction. Require a
    # source run matching the body gutter, font and predicted empty baseline.
    if not any(
        span["dir"] == (1.0, 0.0)
        and span["wmode"] == 0
        and span["type"] == 0
        and span["opacity"] == 1
        and span["font"] == first.font
        and _near(span["size"], first.size)
        and (chars := span["chars"])
        and _near(chars[0][2][0], box.x0)
        and all(_near(char[2][1], expected_baseline) and chr(char[0]).isspace() for char in chars)
        for span in original.get_texttrace()
    ):
        return False
    # Vector tables and artwork may extend alongside the opening rows, even
    # when the band above them is visibly empty.
    if any(
        not kind.endswith("-text") and bounds[1] < opening_bottom and bounds[3] > 0
        for kind, bounds in original.get_bboxlog()
    ):
        return False
    # Outlined text and artwork can be absent from extracted layout. Confirm
    # the area above the first real line is visibly blank, including the margins.
    clip = pymupdf.Rect(0, 0, page.width, box.y0 - 1)
    pixels = original.get_pixmap(
        matrix=pymupdf.Matrix(2, 2), colorspace=pymupdf.csGRAY, clip=clip, annots=False,
    )
    return bool(pixels.width and pixels.height) and min(pixels.samples) >= 250


def _new_paragraph_after_pair(page: PdfPage, rows: list[PdfTextLine]) -> bool:
    """Confirm an indented third line and two subsequent lines back at the gutter."""
    if len(rows) < 5 or not rows[2].text[:1].isupper():
        return False
    prose = [_prose(row, page) for row in rows[:5]]
    if any(line is None for line in prose):
        return False
    first, last, start, second, third = (line for line in prose if line is not None)
    pitch = last.baseline - first.baseline
    gutter = first.line.bbox.x0
    return (
        _is_likely_expected_indent(start.line.bbox.x0 - gutter)
        and all(_near(line.line.bbox.x0, gutter) for line in (second, third))
        and all((line.font, line.size) == (first.font, first.size)
                for line in (start, second, third))
        and all(_near(b.baseline - a.baseline, pitch)
                for a, b in pairwise((last, start, second, third)))
    )


def _early_paragraph_break(
    source: str | bytes, previous: PdfPage, page: PdfPage, rows: list[PdfTextLine],
) -> AuditFinding | None:
    """Check two concluding lines before a confirmed paragraph or subsection.

    A chapter start or a float can require a break. Here the same paragraph
    resumes at the next top margin and finishes before a distinct new block.
    """
    from njit_auditor.rules.pdf_body_heading_spacing import _appears_blank

    if (
        len(rows) < 4
        or not rows[0].text.lstrip()[:1].islower()
        or not rows[1].text.lstrip()[:1].islower() or not rows[1].text.rstrip().endswith(".")
        or rows[0].text.rstrip().endswith((".", "!", "?"))
        or abs(rows[0].bbox.y0 - TOP_MARGIN_PT) > OVERFLOW_TOLERANCE_PT
        or abs(rows[0].bbox.x0 - LEFT_MARGIN_PT) > OVERFLOW_TOLERANCE_PT
        or previous.width != page.width or previous.height != page.height
        or previous.page_number + 1 != page.page_number
        or page_identity(previous).original_page_index + 1
        != page_identity(page).original_page_index
        or previous.text_extraction_unavailable or previous.page_rotation
        or previous.is_visually_landscape
    ):
        return None
    heading = (
        re.fullmatch(r"\d+\.\d+\.\d+", rows[2].text.strip())
        and _near(rows[2].bbox.y0, rows[3].bbox.y0)
        and rows[2].bbox.x1 < rows[3].bbox.x0
        and all(line.spans and all(s.bold for s in line.spans) for line in rows[2:4])
    )
    if not heading and not _new_paragraph_after_pair(page, rows):
        return None
    ending = _reading_order(previous)
    if len(ending) < 3 or ending[-1].text.rstrip().endswith((".", "!", "?")):
        return None
    samples = [_prose(line, previous) for line in ending[-3:]]
    samples.extend(_prose(line, page) for line in rows[:2])
    if any(sample is None for sample in samples):
        return None
    a, b, last, first, final = (sample for sample in samples if sample is not None)
    pitch = last.baseline - b.baseline
    box = last.line.bbox
    if (
        not _near(pitch, b.baseline - a.baseline)
        or not _near(pitch, final.baseline - first.baseline)
        or not 1.7 * last.size <= pitch <= 2.5 * last.size
        or any(
            (sample.font, sample.size) != (last.font, last.size)
            or not _near(sample.line.bbox.x0, box.x0)
            for sample in (a, b, first, final)
        )
        or any(not _near(sample.line.bbox.x1, box.x1) for sample in (a, b, first))
        or final.line.bbox.x1 >= first.line.bbox.x1
    ):
        return None
    # Leave at least a full pitch inside the text area. A second line's
    # descent must also fit the existing bottom-margin line-box allowance.
    bottom = previous.height - BOTTOM_MARGIN_PT
    projected = last.baseline + 2 * pitch + final.line.bbox.y1 - final.baseline
    if box.y1 + pitch > bottom or projected > bottom + BOTTOM_MARGIN_OVERFLOW_TOLERANCE_PT:
        return None
    band = BBox(x0=0, y0=box.y1 + 1, x1=previous.width, y1=max(bottom, projected))
    if not _appears_blank(source, previous, band):
        return None
    return AuditFinding(
        rule_id="P016", severity=Severity.WARNING, page=previous.page_number,
        message="A paragraph appears to break early before its last two lines.",
        details={
            "issue_type": "early_break_in_continuing_paragraph",
            "bbox": format_bbox_detail(box),
            "body_line_pitch_pt": f"{pitch:.1f}",
            "unused_body_height_pt": f"{bottom - box.y1:.1f}",
            "confidence": "medium",
        },
    )


@dataclass(frozen=True)
class _BlockStart:
    page: PdfPage
    line: PdfTextLine
    baseline: float
    size: float
    kind: str
    pitch: float | None
    table_gap: float | None = None


def _block_start(page: PdfPage, rows: list[PdfTextLine]) -> _BlockStart | None:
    """Separate new sections, attached table titles and indented prose from continuations."""
    if len(rows) < 2:
        return None
    first = rows[0]
    span = next((s for s in first.spans if s.text.strip()), None)
    baseline = first.baseline_y
    if (
        span is None or not span.size or baseline is None
        or first.line_dir != (1.0, 0.0) or first.wmode != 0
        or not TOP_MARGIN_PT < first.bbox.y0 < baseline <= first.bbox.y1
        or baseline >= rows[1].bbox.y0
    ):
        return None
    size = span.size
    gutter = _near(first.bbox.x0, LEFT_MARGIN_PT)
    caption = CAPTION_START_RE.match(normalize_caption_candidate_text(first.text))
    if caption:
        if not (gutter and span.bold and caption["label"].lower() == "table"):
            return None
        rules = sorted(
            (rule for rule in page.horizontal_rules
             if _near(rule.x0, first.bbox.x0) and rule.y0 > first.bbox.y1),
            key=lambda rule: rule.y0,
        )
        if len(rules) < 2 or not _near(rules[0].x1, rules[1].x1):
            return None
        # A second line above the top rule must be a single-spaced wrap.
        end = first.bbox.y1
        title_pitch = None
        if rows[1].bbox.y0 < rules[0].y0:
            following = rows[1]
            if (
                following.baseline_y is None or not _near(following.bbox.x0, first.bbox.x0)
                or following.bbox.y1 >= rules[0].y0
            ):
                return None
            end = following.bbox.y1
            title_pitch = 2 * (following.baseline_y - baseline)
        return _BlockStart(page, first, baseline, size, "table", title_pitch, rules[0].y0 - end)

    if re.match(r"^\d+\.\d+(?:\.\d+)?\s+[A-Za-z]", first.text.strip()):
        if not _is_bold_line(first):
            return None
        kind = "section"
        start = 2 if _is_bold_line(rows[1]) else 1
    elif (
        _near(first.bbox.x0, LEFT_MARGIN_PT + EXPECTED_NORMAL_INDENT_PT)
        and first.text[:1].isupper() and _prose(first, page)
    ):
        kind = "paragraph"
        start = 1
    else:
        return None
    opening = _opening(page, rows[start:])
    if opening is None:
        return None
    prose, pitch, _ = opening
    last = rows[start - 1].baseline_y
    if (
        last is None or not _near(prose.baseline - last, pitch)
        or not _near(prose.line.bbox.x0, LEFT_MARGIN_PT) or not _near(size, prose.size)
        or (start == 2 and not (_near(last - baseline, pitch) or _near(last - baseline, pitch / 2)))
    ):
        return None
    return _BlockStart(page, first, baseline, size, kind, pitch)


def _verified_block_gap(
    source: pymupdf.Document, block: _BlockStart, top: float, pitch: float,
) -> AuditFinding | None:
    """Require an explicit empty baseline at the document's observed body origin."""
    page, first = block.page, block.line
    index = page_identity(page).original_page_index
    if not 0 <= index < len(source):
        return None
    physical = source[index]
    if (
        physical.rotation or physical.rect.width != page.width
        or physical.rect.height != page.height
    ):
        return None
    if block.table_gap is not None and block.table_gap > pitch:
        return None
    origins = [LEFT_MARGIN_PT]
    if block.kind == "section":
        right = page.width - RIGHT_MARGIN_PT
        if _line_centered(first, LEFT_MARGIN_PT, right):
            origins.append((LEFT_MARGIN_PT + right) / 2)
    markers = sorted(
        (chars[0][2][1], span["font"], span["bbox"][1])
        for span in physical.get_texttrace()
        if span["dir"] == (1.0, 0.0) and span["wmode"] == 0 and span["type"] == 0
        and span["opacity"] == 1 and _near(span["size"], block.size)
        and (chars := span["chars"]) and chars[0][2][1] < first.bbox.y0
        and any(_near(chars[0][2][0], x) for x in origins)
        and all(_near(c[2][1], chars[0][2][1]) and chr(c[0]).isspace() for c in chars)
    )
    if (
        not markers or not _near(markers[0][0], top)
        or abs(markers[0][2] - TOP_MARGIN_PT) > OVERFLOW_TOLERANCE_PT
    ):
        return None
    if len(markers) == 1:
        if (
            block.kind == "paragraph" or not _near(block.baseline - top, pitch)
            or markers[0][1] != first.spans[0].font
        ):
            return None
    elif len(markers) == 2:
        # Two empty rows can include paragraph spacing before the next block.
        # Verify a single-spaced step and at least a full body pitch in total.
        step = markers[1][0] - top
        remaining = block.baseline - markers[1][0]
        if (
            markers[0][1] != markers[1][1] or block.baseline - top < pitch
            or not _near(min(step, remaining), pitch / 2)
        ):
            return None
    else:
        return None
    clip = pymupdf.Rect(0, 0, page.width, first.bbox.y0 - 1)
    pixels = physical.get_pixmap(
        matrix=pymupdf.Matrix(2, 2), colorspace=pymupdf.csGRAY, clip=clip, annots=False,
    )
    if not pixels.width or not pixels.height or min(pixels.samples) < 250:
        return None
    return AuditFinding(
        rule_id="P016", severity=Severity.WARNING, page=page.page_number,
        message="An empty line appears before the first body block on this page.",
        details={
            "issue_type": "blank_line_above_body_block",
            "bbox": format_bbox_detail(first.bbox),
            "block_kind": block.kind,
            "blank_baseline_pt": f"{top:.1f}",
            "first_text_baseline_pt": f"{block.baseline:.1f}",
            "body_line_pitch_pt": f"{pitch:.1f}",
            "confidence": "high",
            "_preserve_prior_finding_ids": "true",
        },
    )


def check_pdf_body_page_top_spacing(pdf_doc: PdfDocument) -> list[AuditFinding]:
    """Report verified page-boundary gaps in body matter."""
    body_start = find_body_start_page(pdf_doc)
    if body_start is None:
        return []
    reference_pages = references_section_page_numbers(pdf_doc)
    candidates = []
    starts: list[_BlockStart] = []
    references: dict[tuple[float, float, float], set[tuple[float, float]]] = {}
    findings: list[AuditFinding] = []
    for previous, page in pairwise(pdf_doc.pages):
        if (
            previous.page_number < body_start
            or previous.page_number in reference_pages
            or page.page_number in reference_pages
            or page.text_extraction_unavailable
            or page.page_rotation
            or page.is_visually_landscape
            or page.width >= page.height
        ):
            continue
        rows = _reading_order(page)
        if any(_is_named_heading_line(row) for row in rows):
            continue
        opening = _opening(page, rows)
        if opening is None:
            early = _early_paragraph_break(pdf_doc.pdf_source, previous, page, rows)
            if early is not None:
                findings.append(early)
            elif block := _block_start(page, rows):
                starts.append(block)
            continue
        first, pitch, opening_bottom = opening
        if (
            _near(first.line.bbox.x0, LEFT_MARGIN_PT)
            and TOP_MARGIN_PT < first.baseline <= TOP_MARGIN_PT + first.size
        ):
            key = page.width, page.height, first.size
            references.setdefault(key, set()).add((first.baseline, pitch))
        baseline = _reference_baseline(previous, page, first, pitch)
        if baseline is not None:
            candidates.append((page, first, pitch, baseline, opening_bottom))

    if not candidates and not (starts and references):
        return findings
    try:
        source = open_pdf_source(pdf_doc.pdf_source)
    except (OSError, RuntimeError, ValueError):
        return findings
    with source:
        for block in starts:
            key = block.page.width, block.page.height, block.size
            matches = [
                (top, pitch) for top, pitch in references.get(key, set())
                if (block.pitch is None or _near(block.pitch, pitch))
                and pitch - _POSITION_TOLERANCE_PT <= block.baseline - top < 2 * pitch
            ]
            if not matches:
                continue
            top, pitch = min(matches)
            if any(not _near(y, top) or not _near(p, pitch) for y, p in matches):
                continue
            try:
                gap = _verified_block_gap(source, block, top, pitch)
            except (OSError, RuntimeError, ValueError, IndexError):
                continue
            if gap is not None:
                findings.append(gap)
        for page, first, pitch, baseline, opening_bottom in candidates:
            try:
                confirmed = _source_confirms_blank_line(
                    source, page, first, baseline, opening_bottom,
                )
            except (OSError, RuntimeError, ValueError, IndexError):
                continue
            if confirmed:
                findings.append(AuditFinding(
                    rule_id="P016",
                    severity=Severity.WARNING,
                    page=page.page_number,
                    message="An extra blank line appears above the continuing body text.",
                    details={
                        "issue_type": _ISSUE_TYPE,
                        "bbox": format_bbox_detail(first.line.bbox),
                        "blank_baseline_pt": f"{baseline:.1f}",
                        "first_text_baseline_pt": f"{first.baseline:.1f}",
                        "body_line_pitch_pt": f"{pitch:.1f}",
                        "confidence": "high",
                    },
                ))
    return findings
