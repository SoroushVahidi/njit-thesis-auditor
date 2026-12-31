"""Heuristic figure/table caption and title formatting checks for PDF text lines."""

from __future__ import annotations

import re
from math import isfinite
from typing import TYPE_CHECKING

from njit_auditor.models import AuditFinding, Severity
from njit_auditor.pdf_layout import open_pdf_source
from njit_auditor.pdf_models import BBox, PdfDocument, PdfPage, PdfTextLine, format_bbox_detail
from njit_auditor.rules.pdf_headings import normalize_heading_text
from njit_auditor.rules.pdf_page_numbers import PAGE_NUM_RE

if TYPE_CHECKING:
    from njit_auditor.rules.pdf_toc_alignment import TocEntryLine, TocPageContext

TOC_LIKE_HEADINGS = {
    "TABLE OF CONTENTS",
}
LIST_OF_TABLES_HEADINGS = {
    "LIST OF TABLES",
}
LIST_OF_FIGURES_HEADINGS = {
    "LIST OF FIGURES",
}
REFERENCES_LIKE_HEADINGS = {
    "REFERENCES",
    "BIBLIOGRAPHY",
    "WORKS CITED",
}

CAPTION_START_RE = re.compile(
    r"^\s*(?P<label>figure|fig\.|table)\s+(?P<number>[0-9ivxlcdm]+(?:[.\-][0-9ivxlcdm]+)*)"
    r"(?:[.)])?\s+(?P<body>.+)$",
    re.IGNORECASE,
)
CAPTION_NUMBER_PREFIX_RE = re.compile(
    r"^\s*(?P<label>figure|fig\.|table)\s+(?P<number>[0-9ivxlcdm]+(?:[.\-][0-9ivxlcdm]+)*)"
    r"(?:[.)])?",
    re.IGNORECASE,
)
TERMINAL_PUNCT_RE = re.compile(r"[.!?]$")
WORD_RE = re.compile(r"[A-Za-z][A-Za-z\-']*")
EMBEDDED_SENTENCE_RE = re.compile(r"[.!?]\s+[A-Z]")

MIN_CAPTION_BODY_LEN = 14
MIN_WORDS_FOR_CASE_CHECK = 6
MAX_PREVIEW_LEN = 80
SAME_MARGIN_TOLERANCE_PT = 2.0
MAX_PARAGRAPH_GAP_RATIO = 1.2
CAPTION_CONTINUATION_LEFT_TOLERANCE_PT = 12.0
MAX_CAPTION_CONTINUATION_PITCH_RATIO = 1.35

CAPTION_NOTE_START_RE = re.compile(
    r"^(?:source|sources|note|notes|adapted from|reprinted from|"
    r"all photographs were sourced|photographs? (?:by|courtesy)|"
    r"images? (?:by|courtesy)|data source)\b",
    re.IGNORECASE,
)

# Q-rule IDs for P017 findings per Ester's YES/NO audit matrix.
# Keyed by (page_context, issue_type). Body-context findings have no direct Q-rule
# (Q074/Q075 are LoF-specific; Q065 is LoT-specific).
_P017_Q_RULE_MAP: dict[tuple[str, str], str] = {
    ("list_of_tables", "unexpected_terminal_period"): "Q065",
    ("list_of_figures", "missing_terminal_punctuation"): "Q075",
}


class CaptionLine:
    """Normalized caption-like line with page and context metadata."""

    def __init__(
        self,
        page_number: int,
        raw_text: str,
        caption_type: str,
        caption_body: str,
        context: str,
        bbox: BBox | None = None,
        *,
        title_bbox: BBox | None = None,
    ) -> None:
        self.page_number = page_number
        self.raw_text = raw_text
        self.caption_type = caption_type
        self.caption_body = caption_body
        self.context = context
        self.bbox = bbox
        self.title_bbox = title_bbox if title_bbox is not None else bbox


def normalize_caption_text(text: str) -> str:
    """Collapse whitespace and trim caption-like text."""

    return " ".join(text.strip().split())


def normalize_caption_candidate_text(text: str) -> str:
    """Normalize a candidate line for caption-start parsing only.

    Some PDFs extract a real caption start without the visual space between the
    figure/table number and the first caption word, e.g. ``Figure 4.1Caption``.
    Insert that missing boundary only when the line already looks like a
    caption-number prefix and the immediately following character starts an
    uppercase word, so ordinary prose references such as ``Figure 4.1 shows``
    or ``Figure 4.1shows`` do not broaden into caption matches.
    """

    clean = normalize_caption_text(text)
    if CAPTION_START_RE.match(clean):
        return clean
    prefix = CAPTION_NUMBER_PREFIX_RE.match(clean)
    if prefix is None:
        return clean
    end = prefix.end()
    if end >= len(clean):
        return clean
    next_char = clean[end]
    if not next_char.isalpha() or not next_char.isupper():
        return clean
    return f"{clean[:end]} {clean[end:]}"


def _normalized_heading(line: PdfTextLine) -> str:
    return normalize_heading_text(line.text).upper()


def _collect_page_lines(page: PdfPage) -> list[PdfTextLine]:
    lines: list[PdfTextLine] = []
    for block in page.text_blocks:
        lines.extend(block.lines)
    return lines


def _reading_order_page_lines(page: PdfPage) -> list[PdfTextLine]:
    return sorted(_collect_page_lines(page), key=lambda line: line.bbox.y0)


def _page_context(page: PdfPage) -> str:
    headings = {_normalized_heading(line) for line in _collect_page_lines(page)}
    if headings.intersection(TOC_LIKE_HEADINGS):
        return "toc"
    if headings.intersection(LIST_OF_TABLES_HEADINGS):
        return "list_of_tables"
    if headings.intersection(LIST_OF_FIGURES_HEADINGS):
        return "list_of_figures"
    if headings.intersection(REFERENCES_LIKE_HEADINGS):
        return "references"
    return "body"


def _is_page_number_line(text: str) -> bool:
    return bool(text and PAGE_NUM_RE.match(text))


def _line_preview(text: str) -> str:
    return text[:MAX_PREVIEW_LEN]


def _caption_end_preview(text: str) -> str:
    clean = normalize_caption_text(text)
    if len(clean) <= MAX_PREVIEW_LEN:
        return clean
    return clean[-MAX_PREVIEW_LEN:]


def _terminal_punctuation(text: str) -> bool:
    return bool(TERMINAL_PUNCT_RE.search(text))


def has_terminal_caption_punctuation(text: str) -> bool:
    """Recognize a terminal mark immediately inside closing quotation marks."""
    return _terminal_punctuation(text.rstrip().rstrip("\"'”’"))


def _starts_new_caption(text: str) -> bool:
    clean = normalize_caption_candidate_text(text)
    match = CAPTION_START_RE.match(clean)
    return bool(match and not _has_mixed_number_segment(match.group("number")))


def _has_mixed_number_segment(number: str) -> bool:
    """True for inline subfigure references such as ``3.2d`` or ``4a``.

    The caption parser supports both Arabic and Roman numerals, but a single
    segment that combines digits and Roman letters is ordinarily a subfigure or
    subtable reference inside prose, not a standalone caption number.
    """

    for segment in re.split(r"[.\-]", number):
        has_digit = any(char.isdigit() for char in segment)
        has_alpha = any(char.isalpha() for char in segment)
        if has_digit and has_alpha:
            return True
    return False


def _starts_caption_note(text: str) -> bool:
    return bool(CAPTION_NOTE_START_RE.match(normalize_caption_text(text)))


def _reads_as_prose_sentence(caption_body: str) -> bool:
    """True when the body already contains a full sentence followed by another.

    This legacy page-local guard cannot distinguish a multi-sentence caption
    from a paragraph opening with a figure reference without further layout
    evidence. The opt-in logical-caption path may recover a cross-page panel
    description only with a corroborating graphic and continuation structure.
    Other prose-reference exclusions remain unchanged.
    """

    return bool(EMBEDDED_SENTENCE_RE.search(caption_body))


_PROSE_AFTER_TABLE_REF_RE = re.compile(
    r"^(?:The|A|An|This|These|Those)\b.+\b(?:is|are|was|were|has|have|had|"
    r"suggests|shows|compares|presents|indicates|demonstrates|reports)\b",
    re.IGNORECASE,
)


def _reads_as_prose_after_float_reference(caption_body: str) -> bool:
    """True when a Table/Figure body reads as a continuing prose sentence.

    Pattern: ``Table 3.2. The corresponding … is experimentally determined…``
    — determiner-led clause with a finite verb. Real table titles are short
    noun phrases in title case, not full declarative sentences.
    """

    return bool(_PROSE_AFTER_TABLE_REF_RE.search(caption_body))


def _starts_with_lowercase_word(text: str) -> bool:
    for char in text:
        if char.isalpha():
            return char.islower()
    return False


def _next_line_is_paragraph_continuation(
    caption_body: str,
    lines: list[PdfTextLine],
    index: int,
) -> bool:
    """True when the next line on the page reads as the same flowing sentence.

    A real caption is a standalone element: what follows it is either the
    actual figure/table body (a different left edge, often a much larger
    gap than ordinary single-line spacing) or a clear structural break, not
    an unbroken, same-margin, lowercase-starting continuation of the
    candidate line itself. A body sentence that merely opens by referencing
    a figure or table number, by contrast, wraps onto the next line exactly
    like any other sentence in the surrounding paragraph. Because a genuine
    caption still ordinarily starts its own title/sentence with a capitalized
    word after the number, treat this as paragraph flow only when the
    candidate's own body already looks like ordinary running prose.
    """

    if index + 1 >= len(lines):
        return False
    if not _starts_with_lowercase_word(caption_body):
        return False
    current = lines[index]
    following = lines[index + 1]
    next_text = normalize_caption_text(following.text)
    if not next_text or not _starts_with_lowercase_word(next_text):
        return False
    same_left_edge = abs(following.bbox.x0 - current.bbox.x0) < SAME_MARGIN_TOLERANCE_PT
    line_height = current.bbox.y1 - current.bbox.y0
    if not same_left_edge or line_height <= 0:
        return False
    gap_below = following.bbox.y0 - current.bbox.y1
    return gap_below <= line_height * MAX_PARAGRAPH_GAP_RATIO


def _is_caption_continuation_line(
    previous: PdfTextLine,
    following: PdfTextLine,
) -> bool:
    clean = normalize_caption_text(following.text)
    if not clean or _is_page_number_line(clean):
        return False
    if _starts_new_caption(clean) or _starts_caption_note(clean):
        return False
    if abs(following.bbox.x0 - previous.bbox.x0) > CAPTION_CONTINUATION_LEFT_TOLERANCE_PT:
        return False
    pitch = following.bbox.y0 - previous.bbox.y0
    if pitch <= 0:
        return False
    line_height = max(previous.bbox.height, following.bbox.height, 1.0)
    return pitch <= line_height * MAX_CAPTION_CONTINUATION_PITCH_RATIO


def _group_caption_text(
    block_lines: list[PdfTextLine],
    index: int,
    first_body: str,
    *,
    table_title: bool,
    recovered: bool,
) -> tuple[str, str, BBox]:
    lines = [block_lines[index]]
    first = block_lines[index]
    raw_parts = [normalize_caption_text(
        first.text_with_separators if recovered and first.text_with_separators else first.text
    )]
    body_parts = [first_body]
    previous = block_lines[index]
    for following in block_lines[index + 1 :]:
        clean = normalize_caption_text(following.text)
        if not _is_caption_continuation_line(previous, following):
            break
        if recovered and following.text_with_separators:
            clean = normalize_caption_text(following.text_with_separators)
        raw_parts.append(clean)
        body_parts.append(
            normalize_caption_text(following.text_with_separators)
            if table_title and following.text_with_separators else clean
        )
        lines.append(following)
        previous = following
    return (
        normalize_caption_text(" ".join(raw_parts)),
        normalize_caption_text(" ".join(body_parts)),
        BBox(
            x0=min(line.bbox.x0 for line in lines),
            y0=min(line.bbox.y0 for line in lines),
            x1=max(line.bbox.x1 for line in lines),
            y1=max(line.bbox.y1 for line in lines),
        ),
    )


def _likely_title_case_issue(caption_body: str) -> bool:
    words = WORD_RE.findall(caption_body)
    if len(words) < MIN_WORDS_FOR_CASE_CHECK:
        return False
    content_words = [w for w in words if len(w) > 3]
    if len(content_words) < 4:
        return False
    lowercase_count = sum(1 for word in content_words if word[0].islower())
    return (lowercase_count / len(content_words)) >= 0.6


def _likely_sentence_case_issue(caption_body: str) -> bool:
    words = WORD_RE.findall(caption_body)
    if len(words) < MIN_WORDS_FOR_CASE_CHECK:
        return False
    later_words = [w for w in words[1:] if len(w) > 2 and w[1:].islower()]
    if len(later_words) < 4:
        return False
    capitalized_count = sum(1 for word in later_words if word[0].isupper())
    return (capitalized_count / len(later_words)) >= 0.6


def _sentence_case_targets(
    document: PdfDocument, page: PdfPage, caption: CaptionLine,
) -> list[str]:
    """Locate example title-cased words inside the measured figure description."""
    box = caption.title_bbox
    words = WORD_RE.findall(caption.caption_body)
    if box is None or not words:
        return []
    candidates = {w for w in words[1:] if len(w) > 2 and w.istitle()}
    try:
        with open_pdf_source(document.pdf_source) as source:
            index = page.original_page_index
            pdf_page = source[index if index is not None else page.page_number - 1]
            source_words = pdf_page.get_text("words")
    except (OSError, RuntimeError, ValueError, IndexError):
        return []
    targets = []
    for x0, y0, x1, y1, text, *_ in source_words:
        if not (box.x0 <= (x0 + x1) / 2 <= box.x1 and box.y0 <= (y0 + y1) / 2 <= box.y1):
            continue
        word = text.strip(".,:;()")
        if word in candidates and word != words[0]:
            targets.append(format_bbox_detail((x0, y0, x1, y1)))
    return targets[:12]


_APPENDIX_CAPTION = re.compile(
    r"^(?P<label>Figure|Fig\.|Table) (?P<number>[A-Z]\.\d+(?:\.\d+)*)[.)]? (?P<body>.+)$"
)


def _styled_caption_start(line: PdfTextLine) -> re.Match[str] | None:
    """Recover a body label only when a bold number ends at the style break."""
    if not line.spans or not line.spans[0].bold:
        return None
    source = normalize_caption_text(line.text_with_separators or line.text)
    match = CAPTION_START_RE.match(source) or _APPENDIX_CAPTION.match(source)
    if not match:
        return None
    prefix = ""
    for span in line.spans:
        if not span.bold:
            # A number inside ordinary prose, or a wholly bold heading,
            # cannot establish ownership of the following description.
            if prefix == source[:match.start("body")].replace(" ", ""):
                return match
            break
        prefix += "".join(span.text.split())
    return None


def detect_caption_lines(
    pdf_document: PdfDocument, *, recover_styled_labels: bool = False,
) -> list[CaptionLine]:
    """Detect figure/table caption-like lines and attach context."""

    candidates: list[CaptionLine] = []
    for page in pdf_document.pages:
        context = _page_context(page)
        page_lines = _reading_order_page_lines(page)
        page_line_ids = {id(line): index for index, line in enumerate(page_lines)}
        for block in page.text_blocks:
            block_lines = sorted(block.lines, key=lambda line: (line.bbox.y0, line.bbox.x0))
            for block_index, line in enumerate(block_lines):
                index = page_line_ids.get(id(line))
                if index is None:
                    continue
                clean = normalize_caption_text(line.text)
                if not clean or _is_page_number_line(clean):
                    continue
                candidate_text = normalize_caption_candidate_text(clean)
                match = CAPTION_START_RE.match(candidate_text)
                # P017 can recover a prefix lost when whitespace-only spans
                # were dropped. Other layout consumers retain their own scope.
                recovered = False
                if not match and recover_styled_labels and context == "body":
                    match = _styled_caption_start(line)
                    recovered = True
                if not match:
                    continue
                if _has_mixed_number_segment(match.group("number")):
                    continue
                body = normalize_caption_text(match.group("body"))
                if len(body) < MIN_CAPTION_BODY_LEN:
                    continue
                # Both table titles (title case) and figure descriptions (sentence case)
                # capitalize the first word of the body. A lowercase-starting body after
                # "Table/Figure N.N" is almost always an inline cross-reference in prose
                # ("Table 3.1 compares…"), not a standalone caption/title. Same-margin
                # continuation alone is not reliable when the first line's extracted
                # left edge differs from the wrapped paragraph.
                if _starts_with_lowercase_word(body):
                    continue
                if _reads_as_prose_sentence(body):
                    from njit_auditor.rules.pdf_caption_continuations import _owns_graphic

                    if (not recovered or match.group("label").lower() == "table"
                            or not _owns_graphic(page, line)):
                        continue
                if _reads_as_prose_after_float_reference(body):
                    continue
                if _next_line_is_paragraph_continuation(body, page_lines, index):
                    continue
                label = match.group("label").lower()
                caption_type = "table" if label == "table" else "figure"
                table_title = context == "body" and caption_type == "table"
                if table_title and line.text_with_separators:
                    readable = normalize_caption_candidate_text(line.text_with_separators)
                    readable_match = CAPTION_START_RE.match(readable)
                    if readable_match and readable_match.group("number") == match.group("number"):
                        body = normalize_caption_text(readable_match.group("body"))
                raw_text, caption_body, title_bbox = _group_caption_text(
                    block_lines, block_index, body, table_title=table_title, recovered=recovered,
                )
                candidates.append(
                    CaptionLine(
                        page_number=page.page_number,
                        raw_text=raw_text,
                        caption_type=caption_type,
                        caption_body=caption_body,
                        context=context,
                        bbox=line.bbox,
                        title_bbox=title_bbox,
                    )
                )

    return candidates


_FIGURE_LABEL = re.compile(r"^(Figure\s+(\d+(?:\.\d+)*):)\s*(.*)$")


def _regular_label_box(line: PdfTextLine, label: str) -> BBox | None:
    """Require known regular spans covering the label and number exactly."""
    remaining = "".join(label.split())
    for span in line.spans:
        if not span.font or span.bold or span.extracted_bold:
            return None
        text = "".join(span.text.split())
        if not remaining.startswith(text):
            return None
        remaining = remaining[len(text):]
        if not remaining:
            return line.bbox.model_copy(update={"x1": span.bbox.x1})
    return None


def _small_description_box(line: PdfTextLine, label: str) -> BBox | None:
    """Measure only regular prose beside a normal-size label on one baseline."""
    from njit_auditor.rules.pdf_font_compliance import BODY_SIZE_TOLERANCE_PT, EXPECTED_BODY_SIZE_PT

    spans = [span for span in line.spans if span.text.strip()]
    if not spans or spans[0].baseline_y is None:
        return None
    remaining = "".join(label.split())
    prose = []
    for span in spans:
        if span.baseline_y != spans[0].baseline_y:
            break
        text = "".join(span.text.split())
        if not remaining and re.fullmatch(r"\.+\d*|\d+", text):
            break
        if not span.font or span.size is None or not isfinite(span.size) or span.size <= 0:
            return None
        if remaining:
            if not remaining.startswith(text) or (
                abs(span.size - EXPECTED_BODY_SIZE_PT) > BODY_SIZE_TOLERANCE_PT
            ):
                return None
            remaining = remaining[len(text):]
        elif span.bold or span.extracted_bold or (
            span.size >= EXPECTED_BODY_SIZE_PT - BODY_SIZE_TOLERANCE_PT
        ):
            return None
        else:
            prose.append(span)
    if not prose or len("".join(span.text for span in prose).strip()) < MIN_CAPTION_BODY_LEN:
        return None
    return BBox(
        x0=prose[0].bbox.x0, y0=min(span.bbox.y0 for span in prose),
        x1=prose[-1].bbox.x1, y1=max(span.bbox.y1 for span in prose),
    )


def _figure_description_sizes(
    document: PdfDocument, contexts: list[TocPageContext], captions: list[CaptionLine],
) -> list[AuditFinding]:
    """Corroborate undersized figure prose in both the caption and its list entry."""
    from njit_auditor.rules.pdf_toc_alignment import extract_toc_logical_entry_lines

    listed = [
        (context.page.page_number, entry)
        for context in contexts if context.page_type == "list_of_figures"
        for entry in extract_toc_logical_entry_lines(context) if entry.page_number_token
    ]
    if not listed:
        return []
    starts = {
        (c.page_number, c.bbox.x0, c.bbox.y0)
        for c in captions if c.context == "body" and c.caption_type == "figure" and c.bbox
    }
    targets: dict[tuple[int, str], str] = {}
    for page in document.pages:
        for line in _collect_page_lines(page):
            if (page.page_number, line.bbox.x0, line.bbox.y0) not in starts:
                continue
            match = _styled_caption_start(line)
            if not match or match["label"].lower() != "figure":
                continue
            box = _small_description_box(line, match[0][:match.start("body")])
            if box is None:
                continue
            prefix = "".join((match["number"] + match["body"]).split())
            pairs = [
                (p, row) for p, row in listed
                if "".join(row.cleaned_text.split()).startswith(prefix)
            ]
            if len(pairs) != 1:
                continue
            list_page, entry = pairs[0]
            listed_box = _small_description_box(entry.line, match["number"])
            if listed_box is None:
                continue
            targets[page.page_number, format_bbox_detail(box)] = "body"
            targets[list_page, format_bbox_detail(listed_box)] = "list_of_figures"

    return [
        AuditFinding(
            rule_id="P017", severity=Severity.WARNING, page=number,
            message="The figure description appears smaller than its number in both locations.",
            details={
                "issue_type": "figure_description_small_type",
                "caption_type": "figure", "context": context, "bbox": bbox,
                "suggested_fix": (
                    "Use 12 pt for the figure description below the figure and in the "
                    "List of Figures."
                ),
            },
        )
        for (number, bbox), context in targets.items()
    ]


def _wrapped_figure_matches(
    context: TocPageContext, entry: TocEntryLine, page: PdfPage, line: PdfTextLine,
    number: str, body: str,
) -> bool:
    """Verify a missing right-hand fragment against the full printed description."""
    from njit_auditor.rules.pdf_toc_alignment import (
        TOC_ENTRY_MAX_LEFT_FRACTION,
        _assemble_same_baseline_toc_rows,
        _line_text_for_toc,
    )

    bounds = entry.line.bbox
    physical = [
        row for row in _collect_page_lines(context.page)
        if bounds.y0 <= row.bbox.y0 and row.bbox.y1 <= bounds.y1
        and bounds.x0 <= row.bbox.x0 and row.bbox.x1 <= bounds.x1
    ]
    if not any(
        row.bbox.x0 >= context.page.width * TOC_ENTRY_MAX_LEFT_FRACTION
        and any(c.isalpha() for c in row.text) for row in physical
    ):
        return False
    rows = _assemble_same_baseline_toc_rows(physical)
    printed = "".join(" ".join(_line_text_for_toc(row) for row in rows).split())
    following = [row for row in _reading_order_page_lines(page) if row.bbox.y0 > line.bbox.y0]
    _, description, _ = _group_caption_text(
        [line, *following], 0, body, table_title=False, recovered=True,
    )
    prefix = number + "".join(description.split())
    return (
        printed.startswith(prefix)
        and printed[len(prefix):].lstrip(".") == entry.page_number_token
    )


def _figure_label_weight(
    document: PdfDocument, contexts: list[TocPageContext],
) -> list[AuditFinding]:
    """Confirm colon-delimited figure labels against the List of Figures."""
    from njit_auditor.rules.pdf_page_numbers import (
        detect_page_number_candidates,
        is_plausible_page_number_candidate,
    )
    from njit_auditor.rules.pdf_toc_alignment import extract_toc_logical_entry_lines

    listed: dict[str, list[tuple[str, TocPageContext, TocEntryLine]]] = {}
    for context in contexts:
        if context.page_type != "list_of_figures":
            continue
        for entry in extract_toc_logical_entry_lines(context):
            match = re.match(r"^(?:Figure\s+)?(\d+(?:\.\d+)*)\s+(.+)", entry.cleaned_text)
            if match:
                listed.setdefault(match[1], []).append(("".join(match[2].split()), context, entry))
    if not listed:
        return []
    front = {context.page.page_number for context in contexts}
    findings = []
    folios: dict[int, list[str]] | None = None
    for page in document.pages:
        if page.page_number in front or _page_context(page) != "body":
            continue
        lines = _collect_page_lines(page)
        for line in lines:
            match = _FIGURE_LABEL.match((line.text_with_separators or line.text).strip())
            if not match or match[2] not in listed:
                continue
            box = _regular_label_box(line, match[1])
            if box is None:
                continue
            body = match[3]
            if not body:
                # Some labels and descriptions occupy separate runs on one row.
                adjacent = [
                    row for row in lines if row.bbox.x0 >= box.x1
                    and row.bbox.y0 < box.y1 and row.bbox.y1 > box.y0
                ]
                if len(adjacent) != 1:
                    continue
                body = adjacent[0].text_with_separators or adjacent[0].text
            if not body.strip():
                continue
            candidates = listed[match[2]]
            title, context, entry = candidates[-1]
            if not title.startswith("".join(body.split())):
                if len(candidates) != 1 or not entry.is_wrapped or not entry.page_number_token:
                    continue
                if not _wrapped_figure_matches(context, entry, page, line, match[2], body):
                    continue
                if folios is None:
                    folios = {}
                    for token in detect_page_number_candidates(document):
                        if (
                            token.number_style == "arabic"
                            and is_plausible_page_number_candidate(token)
                        ):
                            folios.setdefault(token.page_number, []).append(token.text.strip())
                if folios.get(page.page_number) != [entry.page_number_token]:
                    continue
            findings.append(AuditFinding(
                rule_id="P017", page=page.page_number, severity=Severity.WARNING,
                message="The figure label appears in regular type with a colon after the number.",
                details={
                    "issue_type": "figure_label_not_bold",
                    "caption_type": "figure",
                    "bbox": format_bbox_detail(box),
                    "label_separator": "colon",
                    "suggested_fix": (
                        "Apply bold to the word Figure and its number. "
                        "Remove the colon after the number."
                    ),
                },
            ))
    return findings


class _InlineTableTitle(CaptionLine):
    """A complete bold title ending before regular prose on the same row."""

    weight_box: BBox | None = None


def _has_regular_table_peer(
    page: PdfPage, number: str, listed: list[str], occupied: set[tuple[int, float, float]],
) -> bool:
    """Require another listed table on this page with bold confined to its label."""
    for row in _collect_page_lines(page):
        if (page.page_number, row.bbox.x0, row.bbox.y0) not in occupied:
            continue
        peer = _styled_caption_start(row)
        if not peer or peer["label"].lower() != "table" or peer["number"] == number:
            continue
        start = next(i for i, span in enumerate(row.spans) if not span.bold)
        if any(not span.font or span.bold or span.extracted_bold for span in row.spans[start:]):
            continue
        key = peer["number"] + "".join(peer["body"].split())
        if any(entry.startswith(key) for entry in listed):
            return True
    return False


def _inline_table_titles(
    document: PdfDocument, contexts: list[TocPageContext], known: list[CaptionLine],
) -> list[CaptionLine]:
    """Corroborate a style-delimited table title against its list entry."""
    from njit_auditor.rules.pdf_toc_alignment import extract_toc_logical_entry_lines

    listed = [
        "".join(entry.cleaned_text.removeprefix("Table ").split())
        for context in contexts if context.page_type == "list_of_tables"
        for entry in extract_toc_logical_entry_lines(context)
    ]
    if not listed:
        return []
    front = {context.page.page_number for context in contexts}
    occupied = {
        (c.page_number, c.bbox.x0, c.bbox.y0) for c in known if c.bbox is not None
    }
    titles: list[CaptionLine] = []
    for page in document.pages:
        if page.page_number in front or _page_context(page) != "body":
            continue
        for line in _collect_page_lines(page):
            if not line.spans or not line.spans[0].bold:
                continue
            if (page.page_number, line.bbox.x0, line.bbox.y0) in occupied:
                continue
            source = normalize_caption_text(line.text_with_separators or line.text)
            if not source.startswith("Table "):
                continue
            match = CAPTION_START_RE.match(source) or _APPENDIX_CAPTION.match(source)
            if not match or _has_mixed_number_segment(match["number"]):
                continue
            # A period in an abbreviation or a regular sentence does not
            # establish a title boundary. It must end the entire bold run.
            split = next((i for i, span in enumerate(line.spans) if not span.bold), None)
            if split is None:
                continue
            last = line.spans[split - 1]
            following = line.spans[split]
            if (
                not last.text.rstrip().endswith(".")
                or not following.font or following.extracted_bold
            ):
                continue
            # Whitespace-only runs may be absent from the span list.
            bold = "".join("".join(span.text.split()) for span in line.spans[:split])
            raw = next((
                source[:stop.end()] for stop in re.finditer(r"\.(?= [A-Z])", source)
                if "".join(source[:stop.end()].split()) == bold
            ), "")
            if not raw:
                continue
            body = raw[match.start("body"):]
            if len(body) < MIN_CAPTION_BODY_LEN or not body[0].isupper():
                continue
            if re.search(r"\b(?:[A-Za-z]|[Ee]tc|[Vv]s|[Ee]d)\.$", body):
                continue
            key = match["number"] + "".join(body.split())
            if not any(entry.startswith(key) for entry in listed):
                continue
            box = line.bbox.model_copy(update={"x1": last.bbox.x1})
            title = _InlineTableTitle(page.page_number, raw, "table", body, "body", box)
            if _has_regular_table_peer(page, match["number"], listed, occupied):
                # Highlight title words only if the number ends at a span boundary.
                label = "".join(raw[:match.start("body")].split())
                prefix = ""
                for span in line.spans[:split]:
                    if prefix == label:
                        title.weight_box = box.model_copy(update={"x0": span.bbox.x0})
                        break
                    prefix += "".join(span.text.split())
            titles.append(title)
    return titles


def check_pdf_captions(pdf_document: PdfDocument) -> list[AuditFinding]:
    """Check P017 caption punctuation, capitalization, typography and spacing."""

    from njit_auditor.rules.pdf_title_capitalization import (
        check_njit_title_case_phrase,
        title_case_diagnostic_details,
    )

    findings: list[AuditFinding] = []

    from njit_auditor.rules.pdf_caption_continuations import (
        LogicalCaption,
        detect_logical_caption_lines,
        listed_panel_splits,
        locate_page_caption_end,
    )
    from njit_auditor.rules.pdf_caption_sources import check_caption_sources
    from njit_auditor.rules.pdf_caption_spacing import check_page_caption_spacing
    from njit_auditor.rules.pdf_margins import BOTTOM_MARGIN_PT, TOP_MARGIN_PT
    from njit_auditor.rules.pdf_toc_alignment import (
        detect_toc_like_pages,
        extract_toc_logical_entry_lines,
    )

    pages = {page.page_number: page for page in pdf_document.pages}

    def split_notice(caption: LogicalCaption) -> AuditFinding:
        start, end = caption.fragments
        split = _caption_finding(
            caption, "figure_description_spans_pages", "medium",
            f"The figure description continues from page {start.page_number} "
            f"to page {end.page_number}.",
        )
        review = f"Review pages {start.page_number} and {end.page_number}. "
        fix = "Keep the figure with its complete description where possible."
        page = pages[start.page_number]
        # Association already requires an owning graphic. Only suggest scaling
        # when it is unambiguous and even the gap-free stack exceeds both pages.
        if len(page.graphic_blocks) == 1:
            height = page.graphic_blocks[0].bbox.height + start.bbox.height + end.bbox.height
            available = max(page.height, pages[end.page_number].height)
            if height > available - TOP_MARGIN_PT - BOTTOM_MARGIN_PT:
                fix = (
                    "Reduce the figure proportionally if it stays readable, "
                    "or reflow the complete description."
                )
        split.details["suggested_fix"] = review + fix
        return split

    contexts = detect_toc_like_pages(pdf_document)
    quoted_list_rows: set[tuple[int, float, float]] | None = None
    page_captions = detect_caption_lines(pdf_document, recover_styled_labels=True)
    captions = detect_logical_caption_lines(pdf_document, page_captions=page_captions)
    captions.extend(_inline_table_titles(pdf_document, contexts, captions))
    for caption in captions:
        if caption.context in {"toc", "references"}:
            continue

        if isinstance(caption, _InlineTableTitle) and caption.weight_box is not None:
            findings.append(AuditFinding(
                rule_id="P017", severity=Severity.WARNING, page=caption.page_number,
                message="The title after the table number appears in bold.",
                details={
                    "issue_type": "table_title_bold",
                    "caption_type": "table",
                    "bbox": format_bbox_detail(caption.weight_box),
                    "suggested_fix": (
                        "Keep Table and its number bold. Use regular type for the title words."
                    ),
                },
            ))

        if isinstance(caption, LogicalCaption) and not re.match(
            r"^(?:figure|fig\.)\s+[\d.]+\s*\(continued\)",
            caption.fragments[1].lines[0].text.strip(), re.I,
        ):
            findings.append(split_notice(caption))

        issue_type: str | None = None
        confidence = "medium"
        message = ""
        terminal_text = caption.caption_body
        end_lines: tuple[PdfTextLine, ...] = ()
        end_is_resolved = True
        if caption.context == "body" and not isinstance(
            caption, (LogicalCaption, _InlineTableTitle)
        ):
            end = locate_page_caption_end(pages[caption.page_number], caption)
            if end is not None:
                last_line = end.lines[-1]
                terminal_text = normalize_caption_text(
                    (last_line.text_with_separators or last_line.text)
                    if caption.caption_type == "table" else last_line.text
                )
                end_is_resolved = end.resolved
                end_lines = end.lines
                spacing = check_page_caption_spacing(caption, end)
                if spacing is not None:
                    findings.append(spacing)

        if caption.context == "list_of_tables" and caption.caption_type == "table":
            if caption.caption_body.endswith("."):
                issue_type = "unexpected_terminal_period"
                confidence = "high"
                message = (
                    "Table title entry in List of Tables appears to end with an "
                    "unexpected period."
                )
        elif caption.context == "list_of_figures" and caption.caption_type == "figure":
            if not has_terminal_caption_punctuation(caption.caption_body):
                if quoted_list_rows is None:
                    from njit_auditor.rules.pdf_lof_terminal_punctuation import (
                        quoted_lof_terminal_rows,
                    )

                    quoted_list_rows = quoted_lof_terminal_rows(pdf_document)
                box = caption.bbox
                if box is not None and (
                    caption.page_number, round(box.x0, 1), round(box.y0, 1)
                ) in quoted_list_rows:
                    continue
                issue_type = "missing_terminal_punctuation"
                confidence = "medium"
                message = (
                    "Figure entry in List of Figures appears to be missing terminal "
                    "punctuation."
                )
            # List of Figures capitalization is owned by P024 (R024E). Ester's
            # 2026-11-09 feedback requires sentence case; keep that check
            # in P024 to avoid duplicate List of Figures findings.
        elif caption.context == "body":
            if caption.caption_type == "figure":
                missing = end_is_resolved and not has_terminal_caption_punctuation(terminal_text)
                if missing:
                    findings.append(_caption_finding(
                        caption, "missing_terminal_punctuation", "high",
                        "Figure caption appears to be missing terminal punctuation.",
                        end_lines=end_lines,
                    ))
                # A missing period does not invalidate a complete description.
                # Keep the case check on the measured rows, separate from the
                # final-row punctuation highlight.
                complete_without_period = (
                    missing and end_lines and caption.title_bbox is not None
                    and caption.title_bbox.y1 == end_lines[-1].bbox.y1
                )
                if (
                    has_terminal_caption_punctuation(caption.caption_body)
                    or complete_without_period
                ) and _likely_sentence_case_issue(caption.caption_body):
                    issue_type = "possible_sentence_case_issue"
                    confidence = "low"
                    message = "Figure caption may not follow likely sentence-case style."
            elif caption.caption_type == "table":
                if end_is_resolved and terminal_text.endswith(".."):
                    issue_type = "unexpected_terminal_period"
                    confidence = "high"
                    message = (
                        "Table title/caption appears to contain an obvious punctuation "
                        "problem."
                    )
                elif _likely_title_case_issue(caption.caption_body):
                    issue_type = "possible_title_case_issue"
                    confidence = "low"
                    message = "Table title/caption may not follow likely title-case style."

        if (
            caption.context == "body"
            and caption.caption_type == "table"
            and issue_type != "unexpected_terminal_period"
            and end_is_resolved
            and terminal_text.endswith(".")
        ):
            # Table titles do not end in a period (Ester, Sample B feedback);
            # report it alongside any capitalization issue on the same title.
            findings.append(
                _caption_finding(
                    caption,
                    "unexpected_terminal_period",
                    "medium",
                    "Table title appears to end with a period; table titles do not end "
                    "with a period.",
                    end_lines=end_lines,
                )
            )

        if caption.context == "body" and caption.caption_type == "table":
            all_issues = check_njit_title_case_phrase(caption.caption_body)
            minor_issues = [
                issue for issue in all_issues if issue["reason"] == "minor_word_requires_lowercase"
            ]
            title_issues = all_issues if issue_type == "possible_title_case_issue" else minor_issues
            if title_issues:
                first = (minor_issues or title_issues)[0]
                diagnostic = title_case_diagnostic_details(
                    caption.caption_body, title_issues, subject="table title",
                    title_bbox=caption.title_bbox,
                    complete=(
                        title_issues == all_issues and end_is_resolved
                        and (not end_lines or caption.caption_body.endswith(terminal_text)
                             or (len(end_lines) == 1 and caption.raw_text.endswith(
                                 caption.caption_body
                             )))
                    ),
                )
                finding = _caption_finding(
                    caption,
                    "possible_title_case_issue",
                    first["confidence"] if minor_issues else confidence,
                    "Table title capitalization. " + diagnostic["title_case_changes"],
                )
                finding.details.update(
                    diagnostic,
                    flagged_word=first["word"],
                    corrected_word=first["expected"],
                    expected_or_reason=first["reason"],
                )
                findings.append(finding)
                if issue_type == "possible_title_case_issue":
                    issue_type = None

        if issue_type is None:
            continue

        finding = _caption_finding(caption, issue_type, confidence, message, end_lines=end_lines)
        if issue_type == "possible_sentence_case_issue":
            boxes = _sentence_case_targets(pdf_document, pages[caption.page_number], caption)
            if boxes:
                finding.details.update(bbox=boxes[0], highlight_bboxes=" | ".join(boxes))
        findings.append(finding)

    findings.extend(split_notice(panel) for panel in listed_panel_splits(pdf_document, captions))

    from njit_auditor.pdf_table_continuations import recognize_table_continuations
    from njit_auditor.rules.pdf_continued_table_titles import continued_table_title_reviews
    from njit_auditor.rules.pdf_unlabelled_table import check_unlabelled_tables

    findings.extend(_figure_label_weight(pdf_document, contexts))
    findings.extend(_figure_description_sizes(pdf_document, contexts, page_captions))
    findings.extend(check_caption_sources(pdf_document, contexts, page_captions))
    findings.extend(continued_table_title_reviews(pdf_document))
    findings.extend(check_unlabelled_tables(pdf_document, contexts, page_captions))
    tables = recognize_table_continuations(pdf_document)
    list_rows = [
        (context.page.page_number, entry)
        for context in (contexts if tables else [])
        if context.page_type == "list_of_tables"
        for entry in extract_toc_logical_entry_lines(context)
    ]
    for table in tables:
        table_start, table_end = table.fragments
        number = re.escape(table.number)
        matching = [(page, entry) for page, entry in list_rows
                    if re.match(rf"^(?:Table\s+)?{number}\s", entry.cleaned_text, re.I)]
        continued = re.compile(rf"^(?:Table\s+)?{number}\s+\(continued\)", re.I)
        if any(entry.page_number_token == table_start.document_page_label
               and not continued.match(entry.cleaned_text) for _, entry in matching):
            for page_number, entry in matching:
                if (entry.page_number_token == table_end.document_page_label
                        and continued.match(entry.cleaned_text)):
                    findings.append(AuditFinding(
                        rule_id="P017", severity=Severity.WARNING, page=page_number,
                        message=f"The List of Tables repeats continued Table {table.number}.",
                        details={
                            "issue_type": "continued_table_repeated_list_entry",
                            "bbox": format_bbox_detail(entry.line.bbox),
                            "suggested_fix": (
                                f"Keep only the initial entry for Table {table.number} in the "
                                "list. Retain the continuation label in the body."
                            ),
                        },
                    ))
        if table.association == "notes":
            findings.append(AuditFinding(
                rule_id="P017", severity=Severity.WARNING, page=table_end.page_number,
                message=f"Continued Table {table.number} lacks its numbered continuation label.",
                details={
                    "issue_type": "continued_table_missing_numbered_label",
                    "bbox": format_bbox_detail(table_end.parts[0].bbox),
                    "suggested_fix": f"Add Table {table.number} (Continued) above the repeated "
                    "header on this page.",
                },
            ))
        notes = [part for part in table_end.parts if part.role == "note"]
        if notes and not any(part.role == "cell" for part in table_end.parts):
            findings.append(AuditFinding(
                rule_id="P017", severity=Severity.WARNING, page=table_end.page_number,
                message=(f"Notes for Table {table.number} continue here from "
                         f"page {table_start.page_number}."),
                details={
                    "issue_type": "table_notes_continue_separately",
                    "initial_page": str(table_start.page_number),
                    "continuation_page": str(table_end.page_number),
                    "bbox": format_bbox_detail(notes[0].bbox),
                    "confidence": "medium",
                    "suggested_fix": (
                        f"Review Table {table.number} on pages {table_start.page_number} and "
                        f"{table_end.page_number}. Verify that readers can identify its notes."
                    ),
                },
            ))
    return findings


def _caption_finding(
    caption: CaptionLine, issue_type: str, confidence: str, message: str,
    *, end_lines: tuple[PdfTextLine, ...] = (),
) -> AuditFinding:
    details = {
        "page_number": str(caption.page_number),
        "caption_type": caption.caption_type,
        "issue_type": issue_type,
        "line_preview": _line_preview(caption.raw_text),
        "caption_end_preview": _caption_end_preview(caption.raw_text),
        "confidence": confidence,
        "source_q_rule_id": _P017_Q_RULE_MAP.get((caption.context, issue_type), ""),
    }
    if issue_type == "possible_sentence_case_issue":
        details["suggested_fix"] = (
            "Use sentence case in this figure description. Keep capitals in names and acronyms."
        )
    if issue_type == "unexpected_terminal_period":
        details["caption_context"] = caption.context
        details["suggested_fix"] = (
            "Remove the final period from this List of Tables entry."
            if caption.context == "list_of_tables"
            else "Remove the final period from this table title."
        )
    if issue_type == "missing_terminal_punctuation" and caption.context == "list_of_figures":
        details["caption_context"] = caption.context
        details["suggested_fix"] = "End this List of Figures description with a period."
    if caption.bbox is not None:
        details["bbox"] = format_bbox_detail(caption.bbox)
    if end_lines and issue_type in {"missing_terminal_punctuation", "unexpected_terminal_period"}:
        details["caption_end_preview"] = _caption_end_preview(
            " ".join(line.text_with_separators or line.text for line in end_lines)
        )
        details["line_preview"] = _line_preview(normalize_caption_text(
            end_lines[-1].text_with_separators or end_lines[-1].text
        ))
        if len(end_lines) > 1:
            details["bbox"] = format_bbox_detail(end_lines[-1].bbox)
    from njit_auditor.rules.pdf_caption_continuations import LogicalCaption

    finding_page = caption.page_number
    if isinstance(caption, LogicalCaption):
        first, last = caption.fragments
        details.update({
            "caption_start_page": str(first.page_number),
            "caption_end_page": str(last.page_number),
            "caption_start_document_page_label": first.document_page_label,
            "caption_end_document_page_label": last.document_page_label,
            "caption_start_bbox": format_bbox_detail(first.bbox),
            "caption_end_bbox": format_bbox_detail(last.bbox),
        })
        if issue_type == "missing_terminal_punctuation":
            finding_page = last.page_number
            details["page_number"] = str(finding_page)
            details["bbox"] = format_bbox_detail(last.lines[-1].bbox)
            details["line_preview"] = _line_preview(last.lines[-1].text.strip())
            details["caption_end_preview"] = _caption_end_preview(
                " ".join(line.text.strip() for line in last.lines)
            )
            details["suggested_fix"] = (
                "Add terminal punctuation at the end of the complete figure description "
                f"on physical PDF page {finding_page}."
            )
            if last.document_page_label:
                details["document_page_label"] = last.document_page_label
                details["document_page_label_confidence"] = "medium"
    return AuditFinding(
        rule_id="P017",
        severity=Severity.WARNING,
        page=finding_page,
        message=message,
        details=details,
    )
