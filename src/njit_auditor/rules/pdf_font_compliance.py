"""Heuristic body font compliance check (P026).

Conservative: emits one warning per (page, issue_type) only when a majority of
ordinary body-text spans on that page show the same font issue.

Checks:
  A. Font size (P026B): body text should be approximately 12pt (±1pt, i.e. 11.0–13.0pt).
  B. Font family (P026A): body text should use an accepted NJIT font family.

Accepted font families (no P026A warning):
  - Times New Roman and near-equivalent serifs (NimbusRomNo9L, TeX Gyre Termes, etc.)
  - Arial
  - Computer Modern / CMR / CM Roman (LaTeX default)
  - Latin Modern / LMRoman (common Overleaf body font)
  - Embedded subset variants: e.g. ABCDEF+CMR10, XYZABC+TimesNewRomanPSMT

Math/symbol fonts (CMMI, CMSY, MSAM, MSBM, Symbol, ZapfDingbats):
  - Skipped — not body text.

Sources:
  - Thesis and Dissertation Formatting Guidelines (WIP).docx
  - Ester Flaim formatting-rules feedback (Times/Arial for Word; CM/LM for LaTeX)
"""

from __future__ import annotations

import re

from njit_auditor.models import AuditFinding, Severity
from njit_auditor.pdf_models import (
    BBox,
    PdfDocument,
    PdfPage,
    PdfReadingFrame,
    PdfTextLine,
    PdfTextSpan,
    _displayed_direction,
    format_bbox_detail,
)
from njit_auditor.rules.pdf_body_spacing import (
    CAPTION_PREFIX_RE as _BODY_CAPTION_PREFIX_RE,
)
from njit_auditor.rules.pdf_body_spacing import (
    _estimate_font_size,
    _line_in_bands,
    _table_band_ranges,
)
from njit_auditor.rules.pdf_captions import (
    SAME_MARGIN_TOLERANCE_PT,
    _is_caption_continuation_line,
    detect_caption_lines,
)
from njit_auditor.rules.pdf_figure_table_layout import _candidate_graphic_blocks
from njit_auditor.rules.pdf_headings import EXPECTED_HEADINGS, normalize_heading_text
from njit_auditor.rules.pdf_page_numbers import PAGE_NUM_RE
from njit_auditor.rules.pdf_table_regions import line_in_table, table_regions

# Mirror the top/bottom zone ratio used by P013/P023.
_TOP_ZONE_RATIO = 0.15

# Body-text line quality filters (mirrors P023 thresholds).
_MIN_LINE_LEN = 30
_MIN_ALPHA_COUNT = 15

# Font size compliance.
EXPECTED_BODY_SIZE_PT = 12.0
BODY_SIZE_TOLERANCE_PT = 1.0  # accept spans in [11.0, 13.0] pt

# Per-span bounds: skip obvious non-body spans.
_SPAN_MIN_SIZE = 8.0
_SPAN_MAX_SIZE = 16.0

# Conservative warning thresholds: require both count AND fraction.
_MIN_CANDIDATE_SPANS = 5
_MIN_VIOLATION_COUNT = 5
_MIN_VIOLATION_FRACTION = 0.50

# Embedded subset prefix pattern (e.g., "ABCDEF+TimesNewRomanPSMT").
_SUBSET_PREFIX_RE = re.compile(r"^[A-Z]{6}\+")

# Caption and bullet markers (mirrors P023).
_CAPTION_PREFIX_RE = re.compile(r"^(figure|table)\s+[\divxlcdm]+[.:)]?\s+", re.IGNORECASE)
_BULLET_PREFIX_RE = re.compile(r"^\s*(?:[-*•]|\d+[.)]|[a-zA-Z][.)])\s+")
_SOURCE_NOTE_PREFIX_RE = re.compile(r"^\s*(?:source|sources|note|notes)\s*:", re.IGNORECASE)
_SOURCE_NOTE_ROW_PITCH_PT = 18.0

# Named headings used for page-skip and line-skip decisions.
_NAMED_HEADINGS: frozenset[str] = frozenset(EXPECTED_HEADINGS) | frozenset(
    ["REFERENCES", "BIBLIOGRAPHY", "WORKS CITED", "DEDICATION", "COPYRIGHT PAGE"]
)

# Concatenated heading lines from PDF text extraction (no spaces between words) --
# the same layout artifact independently handled in pdf_frontmatter_headings.py
# (P038) for presence detection. Kept rule-local rather than shared: this gate
# only needs to recognize the page as front matter to skip body-font measurement,
# not to judge phrase correctness. Without this, pages like the Approval Page
# (committee signature block, not body prose) get measured against the 12pt
# body-text rule and produce a false positive (Ester Sample B page 5).
_CONCATENATED_HEADING_VARIANTS: dict[str, str] = {
    "ACKNOWLEDGMENT": "ACKNOWLEDGEMENTS",
    "APPROVALPAGE": "APPROVAL PAGE",
    "BIOGRAPHICALSKETCH": "BIOGRAPHICAL SKETCH",
    "TABLEOFCONTENTS": "TABLE OF CONTENTS",
}

_ACCEPTED_BODY_FONT_EXPECTED = (
    "Times New Roman, Arial, Computer Modern, or Latin Modern"
)

_ACCEPTED_FAMILY_REMEDIATION = (
    "Use Times New Roman or Arial for Word documents, or Computer Modern/Latin Modern "
    "for Overleaf documents, unless your program has approved a different font."
)

# Accepted font substrings (lowercased, separators removed) — no warning if matched.
_TIMES_ACCEPTS: list[str] = [
    "times",
    "nimbusrom",
    "texgyretermes",
    "liberationserif",
    "freeserif",
    "stixgeneral",
    "stix",
]

_ARIAL_ACCEPTS: list[str] = ["arial"]

# Computer Modern / Latin Modern patterns (lowercased, separators removed).
_CM_ACCEPTS: list[str] = [
    "cmr",
    "cmbx",
    "cmti",
    "cmsl",
    "cmb",
    "lmroman",
    "lmbx",
    "lmtti",
    "computermodern",
    "cmroman",
    "latinmodern",
    "latinmodernroman",
]

# Math / symbol font substrings — spans with these are skipped for family checks.
_MATH_FONT_PATTERNS: list[str] = ["cmmi", "cmsy", "cmex", "msam", "msbm", "wasy", "symbol", "zapf"]

ACCEPTED_BODY_FONT_CLASSES = frozenset(
    {"times", "arial", "computer_modern", "math", "unknown"}
)


def _normalize_font(name: str) -> str:
    """Strip embedded-subset prefix and normalize to lowercase, no separators."""
    stripped = _SUBSET_PREFIX_RE.sub("", name)
    return stripped.lower().replace("-", "").replace(" ", "").replace("_", "")


def classify_font(font_name: str | None) -> str:
    """Classify a PDF font name into a body-font family category.

    Returns one of: 'times', 'arial', 'computer_modern', 'math', 'other', 'unknown'.
    """
    if not font_name:
        return "unknown"
    norm = _normalize_font(font_name)
    if any(p in norm for p in _MATH_FONT_PATTERNS):
        return "math"
    if any(p in norm for p in _TIMES_ACCEPTS):
        return "times"
    if any(p in norm for p in _ARIAL_ACCEPTS):
        return "arial"
    if any(norm.startswith(p) or p in norm for p in _CM_ACCEPTS):
        return "computer_modern"
    return "other"


def is_accepted_body_font_family(classification: str) -> bool:
    """Return True when the classified font family should not trigger P026A."""
    return classification in ACCEPTED_BODY_FONT_CLASSES


def _page_has_named_heading(page: PdfPage, headings: frozenset[str]) -> bool:
    for block in page.text_blocks:
        for line in block.lines:
            normalized_upper = normalize_heading_text(line.text).upper()
            if normalized_upper in headings:
                return True
            canonical = _CONCATENATED_HEADING_VARIANTS.get(normalized_upper)
            if canonical is not None and canonical in headings:
                return True
    return False


def _source_note_line_ids(lines: list[PdfTextLine]) -> set[int]:
    """Return ids for figure/table source-note lines and tight continuations."""
    result: set[int] = set()
    ordered = sorted(lines, key=lambda ln: (ln.bbox.y0, ln.bbox.x0))
    index = 0
    while index < len(ordered):
        line = ordered[index]
        clean = " ".join(line.text.strip().split())
        if not _SOURCE_NOTE_PREFIX_RE.match(clean):
            index += 1
            continue
        result.add(id(line))
        prev_top = line.bbox.y0
        next_index = index + 1
        while next_index < len(ordered):
            next_line = ordered[next_index]
            pitch = next_line.bbox.y0 - prev_top
            if pitch <= 0:
                result.add(id(next_line))
                next_index += 1
                continue
            if pitch > _SOURCE_NOTE_ROW_PITCH_PT:
                break
            next_clean = " ".join(next_line.text.strip().split())
            if _CAPTION_PREFIX_RE.match(next_clean) or _BULLET_PREFIX_RE.match(next_clean):
                break
            result.add(id(next_line))
            prev_top = next_line.bbox.y0
            next_index += 1
        index = next_index
    return result


def _table_caption_bboxes_by_page(pdf_doc: PdfDocument) -> dict[int, list[BBox]]:
    """Find table-caption anchors using P026-local extraction tolerance."""
    result: dict[int, list[BBox]] = {}
    for page in pdf_doc.pages:
        for block in page.text_blocks:
            for line in block.lines:
                clean = " ".join(line.text.strip().split())
                if not clean.casefold().startswith("table"):
                    continue
                if _BODY_CAPTION_PREFIX_RE.match(clean) is None:
                    continue
                result.setdefault(page.page_number, []).append(line.bbox)
    return result


def _collect_body_spans(
    page: PdfPage, *, table_bands: list[tuple[float, float]] | None = None,
    regions: list[BBox] | None = None,
) -> list[PdfTextSpan]:
    """Extract candidate body-text spans from a page.

    Excludes margin zones, named headings, page-number lines, captions,
    bullets, very short lines, and low-alpha-density lines.
    """
    top_limit = page.height * _TOP_ZONE_RATIO
    bottom_limit = page.height * (1.0 - _TOP_ZONE_RATIO)
    result: list[PdfTextSpan] = []

    all_lines = [line for block in page.text_blocks for line in block.lines]
    source_note_ids = _source_note_line_ids(all_lines)
    caption_ids = _caption_line_ids(page)
    rotation = PdfReadingFrame.for_page(page).reading_rotation
    figure_regions = _figure_regions(page)
    regions = regions if regions is not None else table_regions(page)

    for block in page.text_blocks:
        if block.bbox.y1 <= top_limit or block.bbox.y0 >= bottom_limit:
            continue
        for line in block.lines:
            if line.line_dir is not None:
                dx, dy = _displayed_direction(line.line_dir, rotation)
                if dx <= 0 or abs(dy) > abs(dx):
                    continue  # Rotated axis labels are not ordinary reading-frame prose.
            if id(line) in caption_ids:
                continue
            if line.bbox.y0 < top_limit or line.bbox.y0 > bottom_limit:
                continue
            if normalize_heading_text(line.text).upper() in _NAMED_HEADINGS:
                continue
            clean = " ".join(line.text.strip().split())
            if not clean:
                continue
            if PAGE_NUM_RE.match(clean):
                continue
            if _CAPTION_PREFIX_RE.match(clean):
                continue
            if _BULLET_PREFIX_RE.match(clean):
                continue
            if id(line) in source_note_ids:
                continue
            if line_in_table(line, regions) or (table_bands and _line_in_bands(line, table_bands)):
                continue
            if len(clean) < _MIN_LINE_LEN:
                continue
            alpha_count = sum(ch.isalpha() for ch in clean)
            if alpha_count < _MIN_ALPHA_COUNT:
                continue
            for span in line.spans:
                if not span.text.strip() or _is_local_script(span, line):
                    continue
                if any(box.x0 <= span.bbox.x0 and box.x1 >= span.bbox.x1
                       and box.y0 <= span.bbox.y0 and box.y1 >= span.bbox.y1
                       for box in figure_regions):
                    continue
                if span.size is None or span.size <= 0:
                    continue
                if span.size < _SPAN_MIN_SIZE or span.size > _SPAN_MAX_SIZE:
                    continue
                result.append(span)

    return result


def _figure_regions(page: PdfPage) -> list[BBox]:
    """Require a nearby figure description and the existing graphic-body gates.

    A background image or an unowned graphic must not exempt ordinary prose.
    Raw span geometry is used here; transformed pages retain text candidates.
    """
    frame = PdfReadingFrame.for_page(page)
    if frame.reading_rotation != 0:
        return []
    regions: list[BBox] = []
    for caption in detect_caption_lines(PdfDocument(path="", pages=[page])):
        if caption.context != "body" or caption.caption_type != "figure" or caption.bbox is None:
            continue
        above, below = _candidate_graphic_blocks(page, frame, caption.bbox)
        regions.extend(graphic.bbox for graphic in above + below)
    return regions


def _caption_line_ids(page: PdfPage) -> set[int]:
    """Exclude recognized descriptions/titles and supported same-block wraps.

    Reuse the caption parser's prose-reference safeguards and continuation
    geometry. Do not discard whole blocks or vertical bands beside a figure.
    """
    anchors = [caption.bbox for caption in detect_caption_lines(
        PdfDocument(path="", pages=[page])) if caption.context == "body"]
    excluded: set[int] = set()
    for block in page.text_blocks:
        previous: PdfTextLine | None = None
        for line in sorted(block.lines, key=lambda ln: (ln.bbox.y0, ln.bbox.x0)):
            if line.bbox in anchors or (
                previous is not None and _is_caption_continuation_line(previous, line)
            ):
                excluded.add(id(line))
                previous = line
            else:
                previous = None
    return excluded


def _is_local_script(span: PdfTextSpan, line: PdfTextLine) -> bool:
    """Require a smaller, baseline-shifted glyph next to larger ordinary text.

    Size alone is never an exemption. Missing origin metadata and same-baseline
    small text remain candidates. Use the existing size/edge tolerances.
    """
    if span.size is None or span.baseline_y is None or not span.text.strip():
        return False
    if any(char.isspace() for char in span.text.strip()):
        return False
    for peer in line.spans:
        if (peer is span or peer.size is None or peer.baseline_y is None
                or not any(char.isalpha() for char in peer.text)):
            continue
        if peer.size - span.size <= BODY_SIZE_TOLERANCE_PT or span.bbox.width > peer.size:
            continue
        if abs(peer.baseline_y - span.baseline_y) <= BODY_SIZE_TOLERANCE_PT:
            continue
        gap = min(abs(span.bbox.x0 - peer.bbox.x1), abs(peer.bbox.x0 - span.bbox.x1))
        if gap <= SAME_MARGIN_TOLERANCE_PT:
            return True
    return False


def _is_table_math_script(span: PdfTextSpan, line: PdfTextLine) -> bool:
    """Identify an upright multi-letter script attached to a math-font nucleus."""
    if span.size is None or span.baseline_y is None or not span.text.strip().isalpha():
        return False
    for peer in line.spans:
        if peer is span or peer.size is None or peer.baseline_y is None:
            continue
        font = _normalize_font(peer.font or "")
        if classify_font(peer.font) != "math" and not font.startswith(("newtxmi", "txmi")):
            continue
        shift = abs(peer.baseline_y - span.baseline_y)
        if (
            span.size <= 0.8 * peer.size
            and BODY_SIZE_TOLERANCE_PT < shift <= 0.6 * peer.size
            and abs(span.bbox.x0 - peer.bbox.x1) <= SAME_MARGIN_TOLERANCE_PT
        ):
            return True
    return False


def check_pdf_font_compliance(pdf_doc: PdfDocument) -> list[AuditFinding]:
    """Emit P026 warnings for body-text pages with repeated font-size or font-family issues.

    One finding per (page, issue_type). Requires both ≥5 violating spans AND ≥50%
    of body-candidate spans on the page to show the same issue.
    """
    findings: list[AuditFinding] = []
    table_caption_bboxes = _table_caption_bboxes_by_page(pdf_doc)

    for page in pdf_doc.pages:
        if _page_has_named_heading(page, _NAMED_HEADINGS):
            continue

        all_lines = [line for block in page.text_blocks for line in block.lines]
        regions = table_regions(page)
        table_bands = _table_band_ranges(
            table_caption_bboxes.get(page.page_number, []),
            all_lines,
            _estimate_font_size(all_lines),
            # Table cells may be laid out at roughly double the 10pt table
            # font's line height; they are still not ordinary body prose.
            row_pitch_ratio=2.5,
            structural_regions=tuple(regions),
        )
        body_spans = _collect_body_spans(page, table_bands=table_bands, regions=regions)
        # TeX's 10pt Computer Modern can extract as 9.96 PDF points.
        table_size_violations = [
            span
            for line in all_lines if line_in_table(line, regions)
            for span in line.spans
            if span.size is not None and 0 < span.size < 9.9
            and len(span.text.strip()) >= 3
            and any(char.isalpha() for char in span.text)
            and not _is_local_script(span, line)
            and not _is_table_math_script(span, line)
            and classify_font(span.font or "") != "math"
        ]
        if table_size_violations:
            first = min(table_size_violations, key=lambda span: span.size or 0)
            findings.append(AuditFinding(
                rule_id="P026",
                severity=Severity.WARNING,
                page=page.page_number,
                message="Text in a table cell appears smaller than the 10pt minimum.",
                details={
                    "issue_type": "possible_table_font_size_issue",
                    "expected": "At least 10pt",
                    "bbox": format_bbox_detail(first.bbox),
                    "suggested_fix": "Use at least 10pt for ordinary text in table cells.",
                    "confidence": "medium",
                },
            ))
        if len(body_spans) < _MIN_CANDIDATE_SPANS:
            continue

        # ---- A. Font-size check (P026B) ----
        size_violations = [
            s for s in body_spans
            if s.size is not None and abs(s.size - EXPECTED_BODY_SIZE_PT) > BODY_SIZE_TOLERANCE_PT
        ]
        if (
            len(size_violations) >= _MIN_VIOLATION_COUNT
            and len(size_violations) / len(body_spans) >= _MIN_VIOLATION_FRACTION
        ):
            observed_sizes = sorted(
                {round(s.size, 1) for s in size_violations if s.size is not None}
            )
            findings.append(
                AuditFinding(
                    rule_id="P026",
                    severity=Severity.WARNING,
                    page=page.page_number,
                    message=(
                        f"Body text on page {page.page_number} may not use 12pt font size."
                    ),
                    details={
                        "page_number": str(page.page_number),
                        "issue_type": "possible_body_font_size_issue",
                        "expected": "12pt (±1pt tolerance: 11.0–13.0pt)",
                        "observed_summary": ", ".join(f"{sz}pt" for sz in observed_sizes[:5]),
                        "affected_span_count": str(len(size_violations)),
                        "candidate_count": str(len(body_spans)),
                        "confidence": "medium",
                        "triage_tier": "informational",
                        "bbox": format_bbox_detail(size_violations[0].bbox),
                        "suggested_fix": (
                            "Set body text to 12pt throughout the document "
                            "(LaTeX: \\normalsize in a 12pt document class; "
                            "Word: select body text and set font size to 12)."
                        ),
                    },
                )
            )

        # ---- B. Font-family check (P026A) ----
        named_spans = [s for s in body_spans if s.font]
        if len(named_spans) < _MIN_CANDIDATE_SPANS:
            continue

        family_violations = [
            s for s in named_spans
            if not is_accepted_body_font_family(classify_font(s.font))
        ]
        if (
            len(family_violations) >= _MIN_VIOLATION_COUNT
            and len(family_violations) / len(named_spans) >= _MIN_VIOLATION_FRACTION
        ):
            observed_fonts = sorted({s.font for s in family_violations if s.font})
            findings.append(
                AuditFinding(
                    rule_id="P026",
                    severity=Severity.WARNING,
                    page=page.page_number,
                    message=(
                        f"Body text on page {page.page_number} may use a font family "
                        f"outside the accepted NJIT options."
                    ),
                    details={
                        "page_number": str(page.page_number),
                        "issue_type": "possible_body_font_family_issue",
                        "expected": _ACCEPTED_BODY_FONT_EXPECTED,
                        "observed_summary": ", ".join(observed_fonts[:4]),
                        "affected_span_count": str(len(family_violations)),
                        "candidate_count": str(len(named_spans)),
                        "confidence": "medium",
                        "triage_tier": "informational",
                        "bbox": format_bbox_detail(family_violations[0].bbox),
                        "suggested_fix": _ACCEPTED_FAMILY_REMEDIATION,
                    },
                )
            )

    return findings
