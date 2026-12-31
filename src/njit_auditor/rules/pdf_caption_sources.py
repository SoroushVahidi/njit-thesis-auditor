"""Review paired caption citations without treating every citation as a credit."""

import re
from collections import Counter

import pymupdf

from njit_auditor.models import AuditFinding, Severity
from njit_auditor.pdf_layout import _page_text_dict, open_pdf_source
from njit_auditor.pdf_models import BBox, PdfDocument, PdfPage, PdfTextLine, format_bbox_detail
from njit_auditor.pdf_title_case_highlights import _title_word_boxes
from njit_auditor.rules.pdf_caption_continuations import locate_page_caption_end
from njit_auditor.rules.pdf_captions import CAPTION_START_RE, CaptionLine, normalize_caption_text
from njit_auditor.rules.pdf_references_citations_structural import references_section_page_numbers
from njit_auditor.rules.pdf_title_capitalization import normalize_title_text
from njit_auditor.rules.pdf_toc_alignment import (
    TocEntryLine,
    TocPageContext,
    extract_toc_logical_entry_lines,
)
from njit_auditor.rules.pdf_toc_list_formatting import _clean_entry_text


def _key(text: str) -> str:
    # The last period may be absorbed by the list's dot leaders.
    return "".join(normalize_title_text(text).split()).removesuffix(".")


def _marker_box(line: PdfTextLine, marker: str) -> BBox | None:
    boxes = [
        span.bbox for span in line.spans if span.text.strip().removesuffix(".") == marker
    ]
    return boxes[0] if len(boxes) == 1 else None


_OPENING_CREDIT = re.compile(r"^From\s*(\[\d+\])([.,])(?=\s*\w)")


def _same_description(
    entry: TocEntryLine, listed: str, key: str, opening: str,
) -> bool:
    text = _key(listed)
    if text == key:
        return True
    if not opening or not entry.is_wrapped:
        return False
    # A word can be split across list rows but fit on one caption line.
    # Only join the exact fragments on either side of a physical row break.
    spans = entry.line.spans
    for left, right in zip(spans, spans[1:]):
        baseline = left.baseline_y if left.baseline_y is not None else left.bbox.y1
        if right.bbox.y0 <= baseline or right.bbox.x0 >= left.bbox.x1:
            continue
        before = re.search(r"([a-z]+)-\s*$", left.text)
        after = re.match(r"\s*([a-z]+)", right.text)
        if before and after:
            split = before[1] + "-" + after[1]
            if text.count(split) == 1 and text.replace(split, before[1] + after[1]) == key:
                return True
    return False


def _opening_box(
    source: pymupdf.Document, page: PdfPage, line: PdfTextLine, opening: str,
) -> str | None:
    """Locate just the credit even if it shares a span with the description."""
    index = page.original_page_index
    physical_index = index if index is not None else page.page_number - 1
    if not 0 <= physical_index < len(source):
        return None
    physical = source[physical_index]
    raw = _page_text_dict(
        physical, raw=True, exclude_annotation_appearances=physical.first_annot is not None,
    )
    b = line.bbox
    boxes = _title_word_boxes(
        raw, pymupdf.Rect(b.x0, b.y0, b.x1, b.y1), opening, f"0,{len(opening)}",
    )
    return boxes[0] if len(boxes) == 1 else None


def check_caption_sources(
    document: PdfDocument, contexts: list[TocPageContext], captions: list[CaptionLine],
) -> list[AuditFinding]:
    """Require identical body and list text and one matching reference label."""
    candidates: list[tuple[CaptionLine, str, str]] = []
    for caption in captions:
        if caption.context != "body" or caption.caption_body.count("[") != 1:
            continue
        if match := re.search(r"(\[\d+\])\.?$", caption.caption_body):
            candidates.append((caption, match[1], ""))
        # Styled captions may lose standalone spaces. Verify the actual
        # word boundaries on the original first line before reporting.
        elif caption.caption_type == "figure" and (
            match := _OPENING_CREDIT.match(caption.caption_body)
        ):
            candidates.append((caption, match[1], f"From {match[1]}{match[2]}"))
    if not candidates:
        return []
    listed = [
        (context.page.page_number, context.page_type, entry)
        for context in contexts if context.page_type in {"list_of_figures", "list_of_tables"}
        for entry in extract_toc_logical_entry_lines(context)
        if entry.page_number_token and "[" in entry.cleaned_text
    ]
    if not listed:
        return []
    pages = {page.page_number: page for page in document.pages}
    labels = Counter(
        label[1] for number in references_section_page_numbers(document)
        for block in pages[number].text_blocks for line in block.lines
        if (label := re.match(r"^\s*(\[\d+\])", line.text))
    )
    findings = []
    for caption, marker, opening in candidates:
        if labels[marker] != 1:
            continue
        page = pages[caption.page_number]
        end = locate_page_caption_end(page, caption)
        if not end or not end.resolved:
            continue
        first = end.lines[0]
        last = end.lines[-1]
        tail = (last.text_with_separators or last.text).strip().removesuffix(".")
        if not opening and not tail.endswith(" " + marker):
            continue
        source = normalize_caption_text(first.text_with_separators or first.text)
        start = CAPTION_START_RE.match(source)
        if not start or (opening and not start["body"].startswith(opening + " ")):
            continue
        kind = caption.caption_type
        key = _key(caption.caption_body)
        matches = [
            (number, entry) for number, context, entry in listed
            if context == f"list_of_{kind}s"
            and (listed_title := _clean_entry_text(entry).split(maxsplit=1))
            and len(listed_title) == 2 and listed_title[0] == start["number"]
            and _same_description(entry, listed_title[1], key, opening)
        ]
        if len(matches) != 1:
            continue
        list_page, entry = matches[0]
        if opening:
            try:
                with open_pdf_source(document.pdf_source) as pdf:
                    original = _opening_box(pdf, page, first, opening)
                    copy = _opening_box(pdf, pages[list_page], entry.line, opening)
            except (pymupdf.FileNotFoundError, pymupdf.FileDataError):
                # A detached layout cannot supply glyph coordinates.
                continue
            if not original or not copy:
                continue
        else:
            body_box = _marker_box(last, marker)
            list_box = _marker_box(entry.line, marker)
            if body_box is None or list_box is None:
                continue
            original, copy = format_bbox_detail(body_box), format_bbox_detail(list_box)
        position = "opening" if opening else "final"
        location = "figure description" if kind == "figure" else "table"
        for target, box in ((caption.page_number, original), (list_page, copy)):
            findings.append(AuditFinding(
                rule_id="P017", severity=Severity.WARNING, page=target,
                message=f"The same {position} citation appears in the caption and its list entry.",
                details={
                    "issue_type": "caption_source_repeated_in_list",
                    "caption_type": kind,
                    "bbox": box,
                    **({"citation_position": position} if opening else {}),
                    "confidence": "medium",
                    "suggested_fix": (
                        f"If this is a source credit, move it below the {location} "
                        f"and omit it from the List of {kind.title()}s."
                    ),
                },
            ))
    return findings
