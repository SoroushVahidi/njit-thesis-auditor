"""Heuristic paragraph indentation checks for layout-aware PDF text lines."""

from __future__ import annotations

import re
from statistics import median

from njit_auditor.models import AuditFinding, Severity
from njit_auditor.pdf_models import BBox, PdfDocument, PdfPage, PdfTextLine, format_bbox_detail
from njit_auditor.pdf_table_continuations import measure_ruled_table_boxes
from njit_auditor.rules.pdf_headings import EXPECTED_HEADINGS, normalize_heading_text
from njit_auditor.rules.pdf_page_numbers import PAGE_NUM_RE

EXPECTED_NORMAL_INDENT_PT = 36.0
INDENT_TOLERANCE_PT = 8.0
STRONG_INDENT_THRESHOLD_PT = 18.0
MIN_TEXT_LEN = 20
MAX_PARAGRAPH_GAP_PT = 14.0
X_GROUP_TOLERANCE_PT = 24.0
FIRST_LINE_INDENT_GROUP_TOLERANCE_PT = 96.0
MAX_LINE_X_SPREAD_PT = 110.0
MAX_FINDINGS_PER_PAGE_ISSUE = 1
NEGATIVE_INDENT_IGNORE_PT = -8.0
MIN_LINES_FOR_MISSING_LATER_INDENT = 4
MIN_LIKELY_INDENTED_PARAGRAPHS_FOR_PAGE_STYLE = 2
MIN_INDENT_STYLE_CONFIDENCE_RATIO = 0.6
SAME_ROW_Y_TOLERANCE_PT = 1.0
# A subscript/superscript glyph immediately preceding a same-baseline split
# can carry a few points of negative kerning into the fragment that follows
# it (e.g. a subscript "i" whose box extends slightly past where the next
# word's box begins) even though the two fragments are genuinely two pieces
# of one row. _merge_same_row_fragments tolerates that much overlap; anything
# more is treated as two visually distinct, non-adjacent elements.
SAME_ROW_OVERLAP_ALLOWANCE_PT = 8.0

# A row split by an inline displayed equation, subscript, or superscript need
# not land its fragments at nearly-identical y0/y1 the way a plain same-baseline
# text split does (SAME_ROW_Y_TOLERANCE_PT) -- a subscript/superscript glyph
# commonly shifts a fragment's bounding box by several points. Vertical extent
# overlap is a more robust "same visual row" signal for that case: this is the
# minimum fraction of the shorter fragment's own height that must be covered by
# the other fragment's vertical extent.
SAME_ROW_OVERLAP_FRACTION = 0.5
# Sanity bound only, not a reverse-fit tolerance: a discarded same-row remnant
# more than this far from the surviving fragment it would be absorbed into is
# treated as unrelated content rather than a truncated prefix of one sentence.
MAX_ROW_REMNANT_ABSORPTION_GAP_PT = 200.0

TOC_LIKE_HEADINGS = {
    "TABLE OF CONTENTS",
    "LIST OF TABLES",
    "LIST OF FIGURES",
}
REFERENCES_LIKE_HEADINGS = {
    "REFERENCES",
    "BIBLIOGRAPHY",
    "WORKS CITED",
}

CAPTION_PREFIX_RE = re.compile(r"^(figure|table)\s+[\divxlcdm]+[.:)]?\s+", re.IGNORECASE)
_CAPTION_NUMBER_RE = re.compile(r"[\divxlcdm]+(?:[.\-][\divxlcdm]+)*[.:)]?", re.IGNORECASE)
BULLET_PREFIX_RE = re.compile(r"^\s*(?:[-*•]|\d+[.)]|[a-zA-Z][.)])\s+")
_BODY_SECTION_HEADING_RE = re.compile(r"^\d+(?:\.\d+)+\s+\S")
_BODY_CHAPTER_HEADING_RE = re.compile(r"^(?:CHAPTER|APPENDIX)\s+[\dA-Z]")
_SECTION_NUMBER_ONLY_RE = re.compile(r"^\d+(?:\.\d+)+$")
_ALGORITHM_HEADING_RE = re.compile(r"^algorithm\s*\d*[:.]?", re.IGNORECASE)
_CODELIKE_CUE_RE = re.compile(r"(?:Input:|range\(|elseif|until|[{}<>])")
_MONOSPACE_FONT_FAMILIES = (
    "courier",
    "cmtt",
    "sftt",
    "inconsolata",
    "liberationmono",
    "dejavusansmono",
    "sourcecodepro",
    "jetbrainsmono",
)
_SOURCE_CODE_STATEMENT_RE = re.compile(
    r"^\s*(?:[A-Za-z_]\w*\s*=[^=]|[A-Za-z_]\w*\s*\(.*\)\s*;|[%#])"
)
# A final period after one of these forms is ambiguous: it can terminate a
# sentence, or it can belong only to the abbreviation. The adjacent-paragraph
# exception requires unambiguous sentence-ending evidence. Initialisms and
# dotted forms (e.g. U.S. and i.e.) are handled as a class rather than by name.
_AMBIGUOUS_PERIOD_ENDING_RE = re.compile(
    r"\b(?:Eq|Eqs|Fig|Figs|Sec|Secs|cf|vs|etc|al|seq|ibid|viz|Dr|Mr|Mrs|Ms|Prof|No|Vol|p|pp|approx|Dept|St|Jr|Sr)\."
    r"$|\b(?:[A-Za-z]\.){2,}$",
    re.IGNORECASE,
)
MAX_CONTINUATION_PREFIX_GAP_PT = 12.0


def first_text_x(line: PdfTextLine) -> float:
    """Return the first text x position for a line."""

    return line.bbox.x0


def _is_page_number_line(line: PdfTextLine) -> bool:
    clean = " ".join(line.text.strip().split())
    return bool(clean and PAGE_NUM_RE.match(clean))


def _is_named_heading_line(line: PdfTextLine) -> bool:
    normalized = normalize_heading_text(line.text)
    return normalized.upper() in EXPECTED_HEADINGS


def _has_glued_caption_lead(line: PdfTextLine) -> bool:
    """Recognize a caption whose PDF spans retain spaces lost in line.text.

    Require a bold label and number followed by regular description text.
    This keeps a prose sentence beginning with a figure reference eligible for
    the paragraph check.
    """
    if len(line.spans) < 3:
        return False
    label, number, description = line.spans[:3]
    return (
        label.text.strip().casefold() in {"figure", "table"}
        and bool(_CAPTION_NUMBER_RE.fullmatch(number.text.strip()))
        and label.bold
        and number.bold
        and not description.bold
        and 0 <= number.bbox.x0 - label.bbox.x1 <= X_GROUP_TOLERANCE_PT
        and 0 <= description.bbox.x0 - number.bbox.x1 <= X_GROUP_TOLERANCE_PT
        and any(char.isalpha() for char in description.text)
    )


def _is_usable_paragraph_line(line: PdfTextLine) -> bool:
    if _is_named_heading_line(line) or _is_page_number_line(line):
        return False
    clean = " ".join(line.text.strip().split())
    if len(clean) < MIN_TEXT_LEN:
        return False
    if BULLET_PREFIX_RE.match(clean):
        return False
    if CAPTION_PREFIX_RE.match(clean) or _has_glued_caption_lead(line):
        return False
    alpha_count = sum(ch.isalpha() for ch in clean)
    if alpha_count < 10:
        return False
    if alpha_count / max(len(clean), 1) < 0.45:
        return False
    return True


def _is_short_extraction_remnant(line: PdfTextLine) -> bool:
    """True for a fragment that fails the paragraph-line usability bar only
    for being short or symbol-heavy -- a subscript, a stray equation glyph,
    or a sentence prefix truncated by an inline displayed equation -- as
    opposed to being excluded for being a heading, page number, bullet, or
    caption. Those are legitimate distinct exclusions that the row-remnant
    absorption below (`_effective_row_start_x`) must never eat.
    """
    if _is_named_heading_line(line) or _is_page_number_line(line):
        return False
    clean = " ".join(line.text.strip().split())
    if not clean:
        return False
    if (
        BULLET_PREFIX_RE.match(clean)
        or CAPTION_PREFIX_RE.match(clean)
        or _has_glued_caption_lead(line)
    ):
        return False
    # A bare section number ("2.4.3") split from its title text onto a
    # separate fragment is a distinct, already-handled structural marker
    # (see _find_split_heading_following_paragraph_indices), not a discarded
    # sentence prefix -- absorbing its x0 into the title text would corrupt
    # that heading detection instead of fixing a sentence-continuation split.
    if _SECTION_NUMBER_ONLY_RE.match(clean):
        return False
    return not _is_usable_paragraph_line(line)


def _vertical_overlap_fraction(a: PdfTextLine, b: PdfTextLine) -> float:
    top = max(a.bbox.y0, b.bbox.y0)
    bottom = min(a.bbox.y1, b.bbox.y1)
    overlap = max(0.0, bottom - top)
    shorter = min(a.bbox.y1 - a.bbox.y0, b.bbox.y1 - b.bbox.y0)
    if shorter <= 0:
        return 0.0
    return overlap / shorter


def _line_trailing_span_is_bold(line: PdfTextLine) -> bool:
    return bool(line.spans) and line.spans[-1].bold


def _is_run_in_heading_lead(candidate: PdfTextLine, following: PdfTextLine) -> bool:
    """True when *candidate* is a bold run-in heading sharing a physical row
    with *following*, regular-styled text (e.g. a LaTeX ``\\paragraph{...}``
    lead-in). ``_merge_same_row_fragments`` correctly refuses to merge these
    two into one text line (that would corrupt the heading's own text), but
    paragraph grouping still needs to know the row's true left edge belongs
    to the bold lead, not to wherever the regular continuation happens to
    start -- otherwise the continuation reads as an orphaned, flush-left
    paragraph start of its own. Requires the same same-row geometry as the
    merge check, but the *opposite* style outcome (a genuine style
    transition, not a same-style extraction split).
    """
    if not _line_trailing_span_is_bold(candidate):
        return False
    # A bare section number ("2.1.3.2") sharing a row with both its own
    # title and the title's run-in body text is also bold and to the title's
    # left -- but it is the distinct, already-handled split-heading marker
    # (see _find_split_heading_following_paragraph_indices), not itself the
    # heading's readable lead-in text. Treating it as the row's left anchor
    # would attribute the paragraph's indent to the section number's
    # position instead of the title's, the same trap
    # _is_short_extraction_remnant already guards against.
    candidate_clean = " ".join(candidate.text.strip().split())
    if _SECTION_NUMBER_ONLY_RE.match(candidate_clean):
        return False
    if _same_run_style(candidate, following):
        return False
    return _vertical_overlap_fraction(candidate, following) >= SAME_ROW_OVERLAP_FRACTION


# A row fragmented by an equation can land its pieces in a sort order that
# does not match strict left-to-right reading order: two fragments visually on
# the same row can carry slightly different y0 values (a subscript/superscript
# nudges its own bounding box), which can sort a leftmost fragment *after* the
# surviving usable one. _effective_row_start_x therefore searches a small
# window of neighboring raw-line entries on both sides rather than assuming
# same-row remnants are strictly, contiguously adjacent-before *index*.
_ROW_REMNANT_SEARCH_WINDOW = 8


def _effective_row_start_x(
    raw_lines: list[PdfTextLine], index: int, body_x: float | None = None
) -> float:
    """Return the true visual left edge of a usable line's printed row.

    An inline displayed equation, subscript, or superscript can split one
    physical text row into several extraction fragments. When the leftmost
    fragment(s) are too short/symbol-heavy to be usable on their own, they
    are silently dropped before paragraph grouping ever sees them -- leaving
    the surviving fragment to start partway across the row, at whatever
    x-position the equation/subscript happened to end. Grouping and indent
    measurement then read that position as a real first-line indent, when it
    is really just where the dropped prefix stopped.

    Scan a bounded neighborhood of *raw_lines* (sorted by (y0, x0),
    unfiltered) for a chain of fragments connected to this line's left edge.
    An equation may split one row into several short pieces, so a genuine
    leftmost prefix need not touch the final usable piece directly. Every link
    must satisfy the same connectivity gate, and every piece must overlap the
    original row. When a body margin is known, only a reachable prefix at
    that margin can change the row start.

    The same window also covers a second, distinct source case: a bold
    run-in heading sharing this line's row (see `_is_run_in_heading_lead`).
    That fragment is fully usable on its own (not a short/symbol-heavy
    remnant) but still marks the row's true visual left edge -- the
    following regular-styled text is a continuation of the same paragraph
    the run-in heading opens, not a fresh paragraph starting mid-row.
    """
    line = raw_lines[index]
    lo = max(0, index - _ROW_REMNANT_SEARCH_WINDOW)
    hi = min(len(raw_lines), index + _ROW_REMNANT_SEARCH_WINDOW + 1)
    connected = {index}
    pending = [index]
    while pending:
        following = raw_lines[pending.pop()]
        for candidate_index in range(lo, hi):
            if candidate_index in connected:
                continue
            candidate = raw_lines[candidate_index]
            if _vertical_overlap_fraction(candidate, line) < SAME_ROW_OVERLAP_FRACTION:
                continue
            if _is_connected_row_prefix(candidate, following):
                connected.add(candidate_index)
                pending.append(candidate_index)
    starts = [
        raw_lines[candidate_index].bbox.x0
        for candidate_index in connected
        if candidate_index != index
        and (
            body_x is None
            or abs(raw_lines[candidate_index].bbox.x0 - body_x) <= INDENT_TOLERANCE_PT
        )
    ]
    return min(starts, default=line.bbox.x0)


def _has_page_heading_in(page: PdfPage, headings: set[str]) -> bool:
    for block in page.text_blocks:
        for line in block.lines:
            normalized = normalize_heading_text(line.text).upper()
            if normalized in headings:
                return True
    return False


def _is_section_heading_line(line: PdfTextLine) -> bool:
    """Return True for section headings that reset first-paragraph indent expectations."""

    if _is_named_heading_line(line):
        return True
    clean = " ".join(line.text.strip().split())
    if not clean or len(clean) > 100:
        return False
    if clean.endswith((",", ";")):
        return False
    if _BODY_SECTION_HEADING_RE.match(clean) or _BODY_CHAPTER_HEADING_RE.match(clean):
        return True
    # A run-in section needs a number, bold title and regular prose, even
    # when the PDF joins them. A bold figure or table label followed by a
    # description is a caption and does not start a new section.
    if len(line.spans) < 3:
        return False
    number, title, prose = line.spans[:3]
    title_text = title.text.strip()
    return (
        bool(_SECTION_NUMBER_ONLY_RE.fullmatch(number.text.strip()))
        and number.bold
        and title.bold
        and not prose.bold
        and title_text.endswith(".")
        and bool(title_text)
        and title_text[0].isupper()
        and 0 <= title.bbox.x0 - number.bbox.x1 <= X_GROUP_TOLERANCE_PT
        and -SAME_ROW_OVERLAP_ALLOWANCE_PT
        <= prose.bbox.x0 - title.bbox.x1
        <= X_GROUP_TOLERANCE_PT
    )


def _paragraph_starts_with_run_in_heading(paragraph: list[PdfTextLine]) -> bool:
    """True when a paragraph's own first line is a bold run-in heading whose
    regular-styled continuation shares the same physical row (e.g. a LaTeX
    ``\\paragraph{...}`` lead-in immediately followed by body prose).

    Such a paragraph's real "first line", for indentation purposes, is the
    bold lead-in itself. The row-remnant reconnection in
    `_effective_row_start_x` / `_is_run_in_heading_lead` is what lets the
    regular continuation and any later lines correctly join this same
    paragraph instead of the continuation being misread as an orphaned new
    paragraph start.
    """
    if len(paragraph) < 2:
        return False
    return _is_run_in_heading_lead(paragraph[0], paragraph[1])


def _has_parallel_section_candidate(page: PdfPage) -> bool:
    """An uncaptioned grid can put a decimal value beside another cell."""
    lines = [line for block in page.text_blocks for line in block.lines]
    return any(
        abs(line.bbox.y0 - peer.bbox.y0) <= SAME_ROW_Y_TOLERANCE_PT
        and (line.bbox.x1 < peer.bbox.x0 or peer.bbox.x1 < line.bbox.x0)
        for line in lines
        if _BODY_SECTION_HEADING_RE.match(line.text.strip())
        for peer in lines
    )


def _find_heading_exempt_paragraph_indices(
    page: PdfPage, paragraphs: list[list[PdfTextLine]], tables: tuple[BBox, ...] = (),
) -> frozenset[int]:
    """Return paragraph indices for opening paragraphs immediately after a heading."""

    exempt: set[int] = set()
    heading_spans: list[tuple[float, float]] = []
    for block in page.text_blocks:
        for line in block.lines:
            # A decimal measurement can look like a numbered section. Its
            # grid cell cannot reset the paragraph sequence outside the table.
            if _is_section_heading_line(line) and not _paragraph_inside_ruled_table([line], tables):
                heading_spans.append((line.bbox.y0, line.bbox.y1))

    for idx, paragraph in enumerate(paragraphs):
        if _is_section_heading_line(paragraph[0]):
            exempt.add(idx)
            continue
        if idx == 0 or not heading_spans:
            continue
        prev_end_y = paragraphs[idx - 1][-1].bbox.y1
        this_start_y = paragraph[0].bbox.y0
        for hy0, hy1 in heading_spans:
            if hy0 >= prev_end_y - 4.0 and hy1 <= this_start_y + 4.0:
                exempt.add(idx)
                break

    return frozenset(exempt)


def _find_split_heading_following_paragraph_indices(
    page: PdfPage, paragraphs: list[list[PdfTextLine]], tables: tuple[BBox, ...] = (),
) -> frozenset[int]:
    """Return paragraph indices that follow split numbered headings like '4.3' + title."""

    exempt: set[int] = set()
    heading_spans: list[tuple[float, float]] = []
    page_lines = sorted(
        (line for block in page.text_blocks for line in block.lines),
        key=lambda line: (line.bbox.y0, line.bbox.x0),
    )
    for index, line in enumerate(page_lines):
        clean = " ".join(line.text.strip().split())
        if not _SECTION_NUMBER_ONLY_RE.match(clean):
            continue
        if _paragraph_inside_ruled_table([line], tables):
            continue
        next_line = page_lines[index + 1] if index + 1 < len(page_lines) else None
        if next_line is None or _paragraph_inside_ruled_table([next_line], tables):
            continue
        next_clean = " ".join(next_line.text.strip().split())
        if (
            next_clean
            and len(next_clean) <= 100
            # Numbered Level-4/5 headings end in a required period, including
            # when the PDF splits their number and title into separate runs.
            and not next_clean.endswith((",", ";"))
            and sum(ch.isalpha() for ch in next_clean) >= 4
        ):
            gap = next_line.bbox.y0 - line.bbox.y1
            if gap <= MAX_PARAGRAPH_GAP_PT:
                heading_spans.append((line.bbox.y0, max(line.bbox.y1, next_line.bbox.y1)))

    for idx, paragraph in enumerate(paragraphs):
        if idx == 0 or not heading_spans:
            continue
        prev_end_y = paragraphs[idx - 1][-1].bbox.y1
        this_start_y = paragraph[0].bbox.y0
        for hy0, hy1 in heading_spans:
            if hy0 >= prev_end_y - 4.0 and hy1 <= this_start_y + 4.0:
                exempt.add(idx)
                break

    return frozenset(exempt)


def _same_run_style(a: PdfTextLine, b: PdfTextLine) -> bool:
    """Return True when the touching ends of two fragments share one text run's style.

    Used to tell a pure extraction split (identical font/weight on both sides,
    e.g. mid-sentence) apart from a genuine run-in heading like a LaTeX
    ``\\paragraph{...}`` title (bold lead-in immediately followed by regular
    body text on the same baseline), which must not be merged.
    """
    if not a.spans or not b.spans:
        return False
    left = a.spans[-1]
    right = b.spans[0]
    return left.font == right.font and left.bold == right.bold and left.italic == right.italic


def _merge_same_row_fragments(lines: list[PdfTextLine]) -> list[PdfTextLine]:
    """Merge line fragments that text extraction split at an identical baseline.

    Some PDF producers emit one visual text row as two non-overlapping runs at
    the same y-coordinates (for example when a sentence spanning a mid-line
    boundary is extracted as separate "line" entries). Left alone, the trailing
    fragment reads as a short line ending a paragraph and the next real line is
    misread as a new paragraph's first line. Merging same-baseline, same-style
    fragments back into one line before paragraph grouping avoids that spurious
    break without touching genuine paragraph boundaries or run-in heading rows
    (bold lead-in + regular continuation).
    """
    merged: list[PdfTextLine] = []
    for line in lines:
        if merged:
            prev = merged[-1]
            same_baseline = (
                abs(line.bbox.y0 - prev.bbox.y0) <= SAME_ROW_Y_TOLERANCE_PT
                and abs(line.bbox.y1 - prev.bbox.y1) <= SAME_ROW_Y_TOLERANCE_PT
            )
            # A subscript/superscript glyph shifts its own fragment's bounding
            # box, so a row split next to one may miss the strict same-baseline
            # test above even though the two fragments are genuinely one row;
            # substantial vertical overlap is a looser but still reliable
            # fallback signal for that case.
            same_row_extent = same_baseline or (
                _vertical_overlap_fraction(prev, line) >= SAME_ROW_OVERLAP_FRACTION
            )
            same_row = (
                same_row_extent
                and line.bbox.x0 > prev.bbox.x1 - SAME_ROW_OVERLAP_ALLOWANCE_PT
                and _same_run_style(prev, line)
            )
            if same_row:
                merged[-1] = PdfTextLine(
                    spans=prev.spans + line.spans,
                    bbox=BBox(x0=prev.bbox.x0, y0=prev.bbox.y0, x1=line.bbox.x1, y1=prev.bbox.y1),
                    text=f"{prev.text} {line.text}".strip(),
                    line_dir=prev.line_dir,
                    wmode=prev.wmode,
                )
                continue
        merged.append(line)
    return merged


def group_lines_into_paragraphs(page: PdfPage) -> list[list[PdfTextLine]]:
    """Group nearby lines into paragraph candidates on a page."""

    if _has_page_heading_in(page, TOC_LIKE_HEADINGS):
        return []

    raw_lines: list[PdfTextLine] = [line for block in page.text_blocks for line in block.lines]
    raw_lines.sort(key=lambda line: (line.bbox.y0, line.bbox.x0))

    # Keep each usable line's raw index so a candidate can be checked against
    # the actual paragraph body margin when a grouping break is encountered.
    # That is the same independent anchor used by the final detector.
    raw_index: dict[tuple[float, float], int] = {}
    lines: list[PdfTextLine] = []
    for index, line in enumerate(raw_lines):
        if not _is_usable_paragraph_line(line):
            continue
        raw_index[(line.bbox.y0, line.bbox.x0)] = index
        lines.append(line)

    if not lines:
        return []

    lines = _merge_same_row_fragments(lines)

    paragraphs: list[list[PdfTextLine]] = []
    current: list[PdfTextLine] = []
    prev_line: PdfTextLine | None = None

    for line in lines:
        if prev_line is None:
            current = [line]
            prev_line = line
            continue

        vertical_gap = line.bbox.y0 - prev_line.bbox.y1
        allowed_x_delta = (
            FIRST_LINE_INDENT_GROUP_TOLERANCE_PT if len(current) == 1 else X_GROUP_TOLERANCE_PT
        )
        x_delta = abs(first_text_x(line) - first_text_x(prev_line))
        joins = vertical_gap <= MAX_PARAGRAPH_GAP_PT and x_delta <= allowed_x_delta

        # An inline displayed equation, subscript, or superscript can split
        # one physical text row so the surviving fragment starts partway
        # across it -- x_delta above then looks too large to continue the
        # paragraph even though it visually does. Retry with the row-remnant
        # candidate only as a way to *reconnect* a break the plain check just
        # found. Use the preceding line's x0 as the expected body margin, so a
        # near-edge fragment in the wrong column cannot erase a real indent.
        line_key = (line.bbox.y0, line.bbox.x0)
        if not joins and line_key in raw_index:
            corrected_x0 = _effective_row_start_x(
                raw_lines, raw_index[line_key], first_text_x(prev_line)
            )
            corrected_x_delta = abs(corrected_x0 - first_text_x(prev_line))
            if (
                corrected_x0 != line.bbox.x0
                and vertical_gap <= MAX_PARAGRAPH_GAP_PT
                and corrected_x_delta <= allowed_x_delta
            ):
                line = PdfTextLine(
                    spans=line.spans,
                    bbox=BBox(x0=corrected_x0, y0=line.bbox.y0, x1=line.bbox.x1, y1=line.bbox.y1),
                    text=line.text,
                    line_dir=line.line_dir,
                    wmode=line.wmode,
                )
                joins = True

        if joins:
            current.append(line)
        else:
            if current:
                paragraphs.append(current)
            current = [line]

        prev_line = line

    if current:
        paragraphs.append(current)

    return [paragraph for paragraph in paragraphs if len(paragraph) >= 2]


def _paragraph_indent_pt(paragraph: list[PdfTextLine]) -> float:
    first_x = first_text_x(paragraph[0])
    rest_x = [first_text_x(line) for line in paragraph[1:]]
    median_rest_x = median(rest_x)
    return first_x - median_rest_x


# Headings whose pages are handled atomically by dedicated detectors.
# ABSTRACT → P044 covers Q002 and Q003.
# ACKNOWLEDGEMENTS → P043 covers Q044 and Q045.
_P015_EXCLUDED_HEADINGS: frozenset[str] = frozenset({"ABSTRACT", "ACKNOWLEDGEMENTS"})


def _find_excluded_page_numbers(pdf_document: PdfDocument) -> set[int]:
    """Return page numbers covered by P043/P044 that P015 should skip."""
    pages: set[int] = set()
    for page in pdf_document.pages:
        for block in page.text_blocks:
            for line in block.lines:
                normalized = normalize_heading_text(line.text).upper()
                if normalized in _P015_EXCLUDED_HEADINGS:
                    pages.add(page.page_number)
                    break
    return pages


def _paragraph_is_low_confidence(paragraph: list[PdfTextLine]) -> bool:
    if len(paragraph) < 3:
        return True
    x_values = [first_text_x(line) for line in paragraph]
    return (max(x_values) - min(x_values)) > MAX_LINE_X_SPREAD_PT


_FIRST_WORD_RE = re.compile(r"[A-Za-z][A-Za-z']*")


def _paragraph_starts_like_continuation(paragraph: list[PdfTextLine]) -> bool:
    # Whitespace-only spans can separate a lowercase connector from a
    # capitalized variable. Inspect the actual first word before applying
    # the mixed-case scientific-term exception.
    lead = paragraph[0]
    first_line = " ".join((lead.text_with_separators or lead.text).split())
    # Searching anywhere in the line turns a formula-led body line such as
    # "{x_k} is ..." into a lowercase-led continuation merely because the
    # first ordinary word after the formula is lowercase. Ester rejected that
    # failure mode. A continuation cue must lead the line itself.
    match = re.match(r"^\s*[,;:]?\s*([A-Za-z][A-Za-z']*)", first_line)
    if not match:
        return False
    word = match.group(1)
    if len(word) == 1 and first_line[match.end() :].lstrip().startswith(("=", "_", "^")):
        # A split mathematical index (for example "k=0...") is not a
        # lowercase prose connector, even when PDF extraction lost spaces.
        return False
    if not word[0].islower():
        return False
    # A lowercase-led word with an internal uppercase letter (e.g. "pH",
    # "mRNA", "eBay", "iPhone") is a mixed-case scientific term, unit, or
    # proper noun -- these start genuine new sentences/paragraphs, not a
    # common all-lowercase connector word (e.g. "where", "which", "since")
    # that starts a continuation clause after a displayed equation. Exclude
    # them so a legitimate, correctly indented new paragraph is not mistaken
    # for a continuation line.
    if any(char.isupper() for char in word[1:]):
        return False
    return True


# A leading "(a)" or "[12]" marker means the lowercase letter inside the
# bracket is a list/citation marker, not the start of a continuation
# sentence -- exclude these from the continuation-indent check below so a
# genuinely new list item or citation-led sentence isn't mistaken for a
# stray "where ..."/"which ..." clause after a displayed equation.
_BRACKETED_LEAD_MARKER_RE = re.compile(r"^\s*[\(\[]")


def _paragraph_starts_like_bracketed_marker(paragraph: list[PdfTextLine]) -> bool:
    first_line = paragraph[0].text.strip()
    return bool(_BRACKETED_LEAD_MARKER_RE.match(first_line))


def _paragraph_is_algorithm_or_code_like(paragraph: list[PdfTextLine]) -> bool:
    line_texts = [" ".join(line.text.strip().split()) for line in paragraph]
    if not line_texts:
        return False
    if _ALGORITHM_HEADING_RE.match(line_texts[0]):
        return True
    # A wrapped code comment may read like prose. Require both a known
    # typewriter font and statements elsewhere in its block: font alone also
    # occurs in ordinary prose, and "mono" is part of proportional font names.
    monospace_lines = sum(
        1 for line in paragraph if line.spans and _is_monospace_font(line.spans[0].font)
    )
    code_statements = sum(bool(_SOURCE_CODE_STATEMENT_RE.search(text)) for text in line_texts)
    if monospace_lines >= 2 and monospace_lines * 2 >= len(paragraph) and code_statements >= 2:
        return True
    cue_lines = sum(1 for text in line_texts if _CODELIKE_CUE_RE.search(text))
    return cue_lines >= 2


def _is_monospace_font(font: str | None) -> bool:
    if not font:
        return False
    family = font.rsplit("+", 1)[-1].casefold().replace("-", "").replace(" ", "")
    return family.startswith(_MONOSPACE_FONT_FAMILIES)


def _shares_font_family(a: PdfTextLine, b: PdfTextLine) -> bool:
    a_fonts = {span.font.rsplit("+", 1)[-1].casefold() for span in a.spans if span.font}
    b_fonts = {span.font.rsplit("+", 1)[-1].casefold() for span in b.spans if span.font}
    return bool(a_fonts & b_fonts)


def _is_connected_row_prefix(
    candidate: PdfTextLine, following: PdfTextLine
) -> bool:
    """Accept a same-row prefix only when its geometry and text fit the row.

    Both paragraph grouping and the final continuation check use this gate.
    A lowercase fragment and matching font are insufficient by themselves:
    the fragment must also meet the visual row and near-edge constraints.
    Both callers also require an independently anchored leftmost prefix before
    changing paragraph grouping or a finding.
    """
    if candidate.bbox.x0 >= following.bbox.x0:
        return False
    if _vertical_overlap_fraction(candidate, following) < SAME_ROW_OVERLAP_FRACTION:
        return False
    if not _is_short_extraction_remnant(candidate):
        # A full bold run-in title can have wider word spacing before its
        # regular-text continuation than a short discarded prose remnant.
        return (
            following.bbox.x0 - candidate.bbox.x1 <= X_GROUP_TOLERANCE_PT
            and _is_run_in_heading_lead(candidate, following)
        )
    is_continuation = _paragraph_starts_like_continuation([following])
    gap_limit = MAX_CONTINUATION_PREFIX_GAP_PT if is_continuation else X_GROUP_TOLERANCE_PT
    if following.bbox.x0 - candidate.bbox.x1 > gap_limit:
        return False
    if following.bbox.x0 - candidate.bbox.x0 > MAX_ROW_REMNANT_ABSORPTION_GAP_PT:
        return False
    if is_continuation:
        return (
            _paragraph_starts_like_continuation([candidate])
            and not candidate.text.rstrip().endswith((".", "!", "?"))
            and _shares_font_family(candidate, following)
        )
    return True


def _first_row_start_x(page: PdfPage, paragraph: list[PdfTextLine]) -> float:
    """Recover a paragraph opener's printed left edge from split PDF runs.

    The grouping pass only uses this correction when it can reconnect a line
    to the paragraph above. A line after a displayed equation cannot join
    across that gap, but its short same-row prefix still proves that the
    apparent indent belongs to an extraction fragment, not the printed row.
    """
    first = paragraph[0]
    body_x = median(first_text_x(line) for line in paragraph[1:])
    raw_lines = sorted(
        (line for block in page.text_blocks for line in block.lines),
        key=lambda line: (line.bbox.y0, line.bbox.x0),
    )
    for index, line in enumerate(raw_lines):
        if line.bbox.y0 == first.bbox.y0 and line.bbox.x0 == first.bbox.x0:
            return _effective_row_start_x(raw_lines, index, body_x)
    return first.bbox.x0


def _follows_completed_adjacent_paragraph(paragraphs: list[list[PdfTextLine]], index: int) -> bool:
    """A nearby new paragraph after terminal punctuation is not a clause continuation."""
    if index == 0:
        return False
    previous = paragraphs[index - 1][-1]
    current = paragraphs[index][0]
    gap = current.bbox.y0 - previous.bbox.y1
    previous_end = previous.text.rstrip().rstrip("\"')]")
    if _AMBIGUOUS_PERIOD_ENDING_RE.search(previous_end):
        return False
    # A question or exclamation can be quoted inside an unfinished sentence
    # ("Why?" she asked). The observed completed-paragraph case ends in a
    # period; keep this exception that narrow.
    return 0 <= gap <= MAX_PARAGRAPH_GAP_PT and previous_end.endswith(".")


def _display_introduction(page: PdfPage, opener: PdfTextLine) -> PdfTextLine | None:
    """Recover an unfinished sentence separated by a comma-terminated equation."""
    from njit_auditor.rules.pdf_font_compliance import classify_font

    preceding = sorted(
        (line for block in page.text_blocks for line in block.lines
         if line.bbox.y1 < opener.bbox.y0 and line.text.strip()),
        key=lambda line: (line.bbox.y0, line.bbox.x0),
    )
    display: list[PdfTextLine] = []
    while preceding and not _is_usable_paragraph_line(preceding[-1]):
        display.append(preceding.pop())
    if not preceding or not display:
        return None
    intro = preceding[-1]
    if (
        intro.text.rstrip().endswith((".", "!", "?"))
        or _is_section_heading_line(intro) or not _shares_font_family(intro, opener)
        or min(line.bbox.y0 for line in display) - intro.bbox.y1 <= MAX_PARAGRAPH_GAP_PT
        or opener.bbox.y0 - max(line.bbox.y1 for line in display) <= MAX_PARAGRAPH_GAP_PT
    ):
        return None
    # A fraction may extract into several rows. Its terminal punctuation
    # belongs to the rightmost fragment, not necessarily the lowest one.
    if (
        not max(display, key=lambda line: line.bbox.x1).text.rstrip().endswith(",")
        or not any("=" in line.text for line in display)
        or not any(classify_font(span.font) == "math" for line in display for span in line.spans)
        or any(line.bbox.x0 <= opener.bbox.x0 or line.bbox.x1 >= intro.bbox.x1
               for line in display)
    ):
        return None
    return intro


def _follows_single_line_introduction(page: PdfPage, opener: PdfTextLine) -> bool:
    # The grouper discards single lines, so the first retained paragraph
    # can still resume a sentence that began on this physical page.
    if not re.match(r"^(?:where|which|with|and|or)\b", opener.text.lstrip()):
        return False
    intro = _display_introduction(page, opener)
    return (
        intro is not None and intro.text.lstrip()[:1].isupper()
        and abs(first_text_x(intro) - first_text_x(opener)) <= INDENT_TOLERANCE_PT
    )


def _is_likely_expected_indent(indent_pt: float) -> bool:
    return abs(indent_pt - EXPECTED_NORMAL_INDENT_PT) <= INDENT_TOLERANCE_PT


def _paragraph_inside_ruled_table(
    paragraph: list[PdfTextLine], tables: tuple[BBox, ...],
) -> bool:
    return any(
        all(
            table.x0 <= line.bbox.x0 < line.bbox.x1 <= table.x1
            and table.y0 <= line.bbox.y0 < line.bbox.y1 <= table.y1
            for line in paragraph
        )
        for table in tables
    )


def _split_level_three_openings(
    page: PdfPage, tables: tuple[BBox, ...],
) -> list[PdfTextLine]:
    """Find opening indents even when paragraph grouping absorbed the heading."""
    from njit_auditor.rules.pdf_body_spacing import _group_into_rows

    def bold(row: list[PdfTextLine]) -> bool:
        return all(line.spans and all(span.bold for span in line.spans) for line in row)

    rows = _group_into_rows([line for block in page.text_blocks for line in block.lines])
    openings = []
    for i, row in enumerate(rows):
        if len(row) < 2 or not bold(row):
            continue
        number, *title = sorted(row, key=first_text_x)
        if (
            not re.fullmatch(r"\d+\.\d+\.\d+", number.text.strip())
            or title[0].bbox.x0 <= number.bbox.x1
            or not any(ch.isalpha() for line in title for ch in line.text)
        ):
            continue
        end = i
        if i + 1 < len(rows) and bold(rows[i + 1]):
            wrap = min(rows[i + 1], key=first_text_x)
            if (abs(wrap.bbox.x0 - title[0].bbox.x0) > SAME_ROW_Y_TOLERANCE_PT
                    or wrap.bbox.y0 - title[0].bbox.y1 > MAX_PARAGRAPH_GAP_PT):
                continue
            end += 1
        following = rows[end + 1:end + 4]
        if len(following) != 3 or any(len(group) != 1 for group in following):
            continue
        paragraph = [group[0] for group in following]
        first = paragraph[0]
        previous_bottom = max(line.bbox.y1 for line in rows[end])
        if any(
            not _is_usable_paragraph_line(line) or not line.spans
            or any(span.bold for span in line.spans)
            or not 0 <= line.bbox.y0 - bottom <= MAX_PARAGRAPH_GAP_PT
            for line, bottom in zip(
                paragraph, (previous_bottom, first.bbox.y1, paragraph[1].bbox.y1), strict=True
            )
        ):
            continue
        if (
            not first.text.strip()[:1].isupper()
            or any(abs(line.bbox.x0 - number.bbox.x0) > SAME_ROW_Y_TOLERANCE_PT
                   for line in paragraph[1:])
            or _paragraph_is_low_confidence(paragraph)
            or _paragraph_indent_pt(paragraph) < STRONG_INDENT_THRESHOLD_PT
            or _paragraph_is_algorithm_or_code_like(paragraph)
            or _paragraph_inside_ruled_table(paragraph, tables)
            or any(graphic.bbox.y0 <= first.bbox.y0 <= graphic.bbox.y1
                   for graphic in page.vector_graphics)
        ):
            continue
        openings.append(first)
    return openings


def _inside_vector_graphic(page: PdfPage, box: BBox) -> bool:
    return any(
        g.bbox.x0 <= box.x0 and box.x1 <= g.bbox.x1
        and g.bbox.y0 <= box.y0 and box.y1 <= g.bbox.y1
        for g in page.vector_graphics
    )


def _continuation_warning(
    page: PdfPage, idx: int, line: PdfTextLine, count: int, indent_pt: float,
) -> AuditFinding:
    return AuditFinding(
        rule_id="P015",
        severity=Severity.WARNING,
        page=page.page_number,
        message=(
            "Line continuing the previous sentence (e.g. after a displayed "
            "equation) appears to have a paragraph-style indent."
        ),
        details={
            "page_number": str(page.page_number),
            "issue_type": "unexpected_indent_on_continuation_line",
            "indent_pt": f"{indent_pt:.1f}",
            "expected": "flush_left_continuation_line",
            "paragraph_line_count": str(count),
            "paragraph_index": str(idx + 1),
            "bbox": format_bbox_detail(line.bbox),
            "confidence": "medium",
            "suggested_fix": (
                "Remove the first-line indent from this line -- it "
                "continues the previous sentence rather than starting a "
                "new paragraph."
            ),
        },
    )


def _terminal_display_clause(
    page: PdfPage, paragraphs: list[list[PdfTextLine]], idx: int,
) -> AuditFinding | None:
    """Resolve two adjacent indents separated by a sentence boundary.

    A single line finishing a displayed formula's sentence can group with
    the next paragraph's first line. Check both reconstructed paragraphs
    and require agreement on the body margin and normal indent.
    """
    group = paragraphs[idx]
    if len(group) != 2 or not _paragraph_starts_like_continuation(group):
        return None
    tail, opening = group
    if not tail.text.rstrip().endswith(".") or not opening.text.lstrip()[:1].isupper():
        return None
    before, after = paragraphs[idx - 1], paragraphs[idx + 1]
    if not 0 <= after[0].bbox.y0 - opening.bbox.y1 <= MAX_PARAGRAPH_GAP_PT:
        return None
    if not _shares_font_family(tail, opening) or not _shares_font_family(opening, after[0]):
        return None
    for paragraph in ([*before, tail], [opening, *after]):
        if (
            _paragraph_is_low_confidence(paragraph)
            or _paragraph_is_algorithm_or_code_like(paragraph)
        ):
            return None
    margin = median(first_text_x(line) for line in before[1:])
    if any(abs(first_text_x(line) - margin) > INDENT_TOLERANCE_PT for line in after):
        return None
    indent = first_text_x(tail) - margin
    if indent < STRONG_INDENT_THRESHOLD_PT or any(
        abs(first_text_x(line) - first_text_x(tail)) > INDENT_TOLERANCE_PT
        for line in (before[0], opening)
    ):
        return None
    if _display_introduction(page, tail) != before[-1]:
        return None
    if any(
        line.bbox.x0 < tail.bbox.x0 and _vertical_overlap_fraction(line, tail) > 0
        for block in page.text_blocks for line in block.lines
    ):
        return None
    return _continuation_warning(page, idx - 1, tail, len(before) + 1, indent)


def check_pdf_indentation(pdf_document: PdfDocument) -> list[AuditFinding]:
    """Emit P015 indentation warnings for body-text paragraph layout.

    Skips Abstract pages (Q002/Q003 handled atomically by P044) and Acknowledgements
    pages (Q044/Q045 handled atomically by P043).  P015A flags a first paragraph after
    a section heading that is indented; P015B flags later body paragraphs missing
    first-line indent when the page style supports indentation.
    """
    findings: list[AuditFinding] = []
    excluded_pages = _find_excluded_page_numbers(pdf_document)

    from njit_auditor.rules.pdf_caption_continuations import locate_page_caption_end
    from njit_auditor.rules.pdf_captions import detect_caption_lines

    captions = detect_caption_lines(pdf_document)
    for page in pdf_document.pages:
        if page.page_number in excluded_pages:
            continue
        if _has_page_heading_in(page, REFERENCES_LIKE_HEADINGS):
            continue
        paragraphs = group_lines_into_paragraphs(page)
        if not paragraphs:
            continue

        # Horizontal rules are preloaded only on pages with a caption hint.
        # A parallel decimal row warrants measuring the source grid too.
        tables = (
            measure_ruled_table_boxes(pdf_document.pdf_source, page)
            if len(page.horizontal_rules) >= 3 else ()
        )
        heading_tables = tables
        if not page.horizontal_rules and _has_parallel_section_candidate(page):
            heading_tables = measure_ruled_table_boxes(pdf_document.pdf_source, page)
        heading_exempt = _find_heading_exempt_paragraph_indices(page, paragraphs, heading_tables)
        split_heading_exempt = _find_split_heading_following_paragraph_indices(
            page, paragraphs, heading_tables,
        )
        style_baseline_exempt = heading_exempt | frozenset(
            idx
            for idx, paragraph in enumerate(paragraphs)
            if _paragraph_starts_with_run_in_heading(paragraph)
        )

        paragraph_data: list[tuple[int, list[PdfTextLine], float]] = []
        for idx, paragraph in enumerate(paragraphs):
            if _paragraph_is_low_confidence(paragraph):
                continue
            paragraph_data.append((idx, paragraph, _paragraph_indent_pt(paragraph)))
        if not paragraph_data and len(paragraphs) < 3:
            continue

        likely_indented_count = 0
        likely_not_indented_count = 0
        for idx, paragraph, indent_pt in paragraph_data:
            if idx in style_baseline_exempt:
                continue
            if idx in split_heading_exempt:
                continue
            if _paragraph_starts_like_continuation(paragraph):
                continue
            if _paragraph_is_algorithm_or_code_like(paragraph):
                continue
            if indent_pt >= STRONG_INDENT_THRESHOLD_PT:
                likely_indented_count += 1
            elif (
                NEGATIVE_INDENT_IGNORE_PT <= indent_pt < STRONG_INDENT_THRESHOLD_PT
                and len(paragraph) >= MIN_LINES_FOR_MISSING_LATER_INDENT
            ):
                likely_not_indented_count += 1

        comparable_count = likely_indented_count + likely_not_indented_count
        page_has_high_confidence_indent_style = (
            likely_indented_count >= MIN_LIKELY_INDENTED_PARAGRAPHS_FOR_PAGE_STYLE
            and comparable_count > 0
            and (likely_indented_count / comparable_count) >= MIN_INDENT_STYLE_CONFIDENCE_RATIO
        )

        seen_indented_paragraph = False
        page_issue_findings: dict[str, AuditFinding] = {}
        caption_lines = {
            (line.bbox.y0, line.bbox.x0)
            for caption in captions if caption.page_number == page.page_number
            and caption.context == "body"
            if (end := locate_page_caption_end(page, caption)) is not None
            for line in end.lines
        }
        for idx, paragraph, indent_pt in paragraph_data:
            if (paragraph[0].bbox.y0, paragraph[0].bbox.x0) in caption_lines:
                continue
            if indent_pt >= STRONG_INDENT_THRESHOLD_PT:
                seen_indented_paragraph = True
            if _inside_vector_graphic(page, paragraph[0].bbox):
                continue
            if _paragraph_inside_ruled_table(paragraph, tables):
                continue
            if idx in heading_exempt and indent_pt >= STRONG_INDENT_THRESHOLD_PT:
                current = AuditFinding(
                    rule_id="P015",
                    severity=Severity.WARNING,
                    page=page.page_number,
                    message=(
                        "First paragraph after a heading appears indented but should be flush-left."
                    ),
                    details={
                        "page_number": str(page.page_number),
                        "issue_type": "unexpected_opening_indent",
                        "indent_pt": f"{indent_pt:.1f}",
                        "expected": "flush_left_opening_paragraph",
                        "paragraph_line_count": str(len(paragraph)),
                        "paragraph_index": str(idx + 1),
                        "bbox": format_bbox_detail(paragraph[0].bbox),
                        "confidence": "high",
                        "suggested_fix": (
                            "Remove the first-line indent from the first paragraph "
                            "after the heading."
                        ),
                    },
                )
                page_issue_findings["unexpected_opening_indent"] = current

            if (
                idx not in heading_exempt
                and idx not in split_heading_exempt
                and _paragraph_starts_like_continuation(paragraph)
                and not _paragraph_starts_like_bracketed_marker(paragraph)
                and not _paragraph_is_algorithm_or_code_like(paragraph)
                and not _follows_completed_adjacent_paragraph(paragraphs, idx)
                and indent_pt >= STRONG_INDENT_THRESHOLD_PT
                and (idx >= 1 or _follows_single_line_introduction(page, paragraph[0]))
                and _first_row_start_x(page, paragraph)
                - median(first_text_x(line) for line in paragraph[1:])
                >= STRONG_INDENT_THRESHOLD_PT
            ):
                current = _continuation_warning(page, idx, paragraph[0], len(paragraph), indent_pt)
                existing = page_issue_findings.get("unexpected_indent_on_continuation_line")
                # An inferred single-line introduction fills an empty slot only.
                # Preserve the existing target when another group qualifies.
                if (
                    existing is None or existing.details["paragraph_index"] == "1"
                    or indent_pt > float(existing.details["indent_pt"])
                ):
                    page_issue_findings["unexpected_indent_on_continuation_line"] = current

            # Detect body-text paragraphs after the first that are missing first-line indent.
            if idx >= 1:
                if idx in heading_exempt:
                    continue
                if idx in split_heading_exempt:
                    continue
                if _paragraph_starts_like_continuation(paragraph):
                    continue
                if _paragraph_is_algorithm_or_code_like(paragraph):
                    continue
                likely_indented = _is_likely_expected_indent(indent_pt)
                if likely_indented or not seen_indented_paragraph:
                    continue
                if not page_has_high_confidence_indent_style:
                    continue
                if len(paragraph) < MIN_LINES_FOR_MISSING_LATER_INDENT:
                    continue
                if NEGATIVE_INDENT_IGNORE_PT <= indent_pt < STRONG_INDENT_THRESHOLD_PT:
                    # A line following an unfinished sentence is its
                    # continuation, even when PDF text grouping split it into
                    # another paragraph: a new paragraph always comes after a
                    # sentence ends (Ester, R015 feedback). This covers bold
                    # run-in leads whose text wraps, and prose that resumes
                    # after a displayed equation (the equation number or the
                    # formula itself ends the previous "paragraph").
                    previous_text = (
                        paragraphs[idx - 1][-1].text.rstrip() if paragraphs[idx - 1] else ""
                    )
                    if previous_text and not re.search(r"[.!?][\s\"')\]]*$", previous_text):
                        continue
                    existing = page_issue_findings.get("missing_later_indent")
                    current = AuditFinding(
                        rule_id="P015",
                        severity=Severity.WARNING,
                        page=page.page_number,
                        message=(
                            "Later paragraph appears to be missing expected first-line indentation."
                        ),
                        details={
                            "page_number": str(page.page_number),
                            "issue_type": "missing_later_indent",
                            "indent_pt": f"{indent_pt:.1f}",
                            "expected": "first_line_indent_approx_36pt",
                            "paragraph_line_count": str(len(paragraph)),
                            "paragraph_index": str(idx + 1),
                            "bbox": format_bbox_detail(paragraph[0].bbox),
                            "confidence": "high",
                            "suggested_fix": (
                                "Apply a first-line indent to each body paragraph after "
                                "the first paragraph in the section."
                            ),
                        },
                    )
                    if existing is None:
                        page_issue_findings["missing_later_indent"] = current
                    else:
                        existing_indent = float(existing.details.get("indent_pt", "999"))
                        if indent_pt < existing_indent:
                            page_issue_findings["missing_later_indent"] = current

        if "unexpected_opening_indent" not in page_issue_findings:
            openings = _split_level_three_openings(page, tables)
            if openings:
                boxes = [format_bbox_detail(line.bbox) for line in openings]
                page_issue_findings["unexpected_opening_indent"] = AuditFinding(
                    rule_id="P015", severity=Severity.WARNING, page=page.page_number,
                    message="Opening paragraphs after level-three headings should be flush left.",
                    details={
                        "page_number": str(page.page_number),
                        "issue_type": "unexpected_opening_indent",
                        "expected": "flush_left_opening_paragraph",
                        "bbox": boxes[0],
                        "highlight_bboxes": " | ".join(boxes),
                        "confidence": "high",
                        "suggested_fix": (
                            "Remove the first-line indent from each highlighted opening paragraph."
                        ),
                    },
                )
        if "unexpected_indent_on_continuation_line" not in page_issue_findings:
            for idx in range(1, len(paragraphs) - 1):
                if idx in heading_exempt or idx in split_heading_exempt:
                    continue
                tail = paragraphs[idx][0]
                if (tail.bbox.y0, tail.bbox.x0) in caption_lines or _paragraph_inside_ruled_table(
                    [tail], tables,
                ):
                    continue
                if _inside_vector_graphic(page, tail.bbox):
                    continue
                fallback = _terminal_display_clause(page, paragraphs, idx)
                if fallback is not None:
                    page_issue_findings["unexpected_indent_on_continuation_line"] = fallback
                    break

        if page_issue_findings and MAX_FINDINGS_PER_PAGE_ISSUE >= 1:
            findings.extend(page_issue_findings.values())

    return findings
