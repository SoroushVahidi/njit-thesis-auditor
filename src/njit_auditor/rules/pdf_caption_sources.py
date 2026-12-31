"""Review paired final citations without treating every citation as a credit."""

import re
from collections import Counter

from njit_auditor.models import AuditFinding, Severity
from njit_auditor.pdf_models import BBox, PdfDocument, PdfTextLine, format_bbox_detail
from njit_auditor.rules.pdf_caption_continuations import locate_page_caption_end
from njit_auditor.rules.pdf_captions import CAPTION_START_RE, CaptionLine, normalize_caption_text
from njit_auditor.rules.pdf_references_citations_structural import references_section_page_numbers
from njit_auditor.rules.pdf_title_capitalization import normalize_title_text
from njit_auditor.rules.pdf_toc_alignment import TocPageContext, extract_toc_logical_entry_lines
from njit_auditor.rules.pdf_toc_list_formatting import _clean_entry_text


def _key(text: str) -> str:
    # The last period may be absorbed by the list's dot leaders.
    return "".join(normalize_title_text(text).split()).removesuffix(".")


def _marker_box(line: PdfTextLine, marker: str) -> BBox | None:
    boxes = [
        span.bbox for span in line.spans if span.text.strip().removesuffix(".") == marker
    ]
    return boxes[0] if len(boxes) == 1 else None


def check_caption_sources(
    document: PdfDocument, contexts: list[TocPageContext], captions: list[CaptionLine],
) -> list[AuditFinding]:
    """Require identical body and list text and one matching reference label."""
    candidates = [
        (caption, match[1])
        for caption in captions
        if caption.context == "body" and caption.caption_body.count("[") == 1
        and (match := re.search(r"(\[\d+\])\.?$", caption.caption_body))
    ]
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
    for caption, marker in candidates:
        if labels[marker] != 1:
            continue
        page = pages[caption.page_number]
        end = locate_page_caption_end(page, caption)
        if not end or not end.resolved:
            continue
        first = end.lines[0]
        last = end.lines[-1]
        tail = (last.text_with_separators or last.text).strip().removesuffix(".")
        if not tail.endswith(" " + marker):
            continue
        source = normalize_caption_text(first.text_with_separators or first.text)
        start = CAPTION_START_RE.match(source)
        if not start:
            continue
        kind = caption.caption_type
        key = _key(caption.caption_body)
        matches = [
            (number, entry) for number, context, entry in listed
            if context == f"list_of_{kind}s"
            and (listed_title := _clean_entry_text(entry).split(maxsplit=1))
            and len(listed_title) == 2 and listed_title[0] == start["number"]
            and _key(listed_title[1]) == key
        ]
        if len(matches) != 1:
            continue
        list_page, entry = matches[0]
        original = _marker_box(end.lines[-1], marker)
        copy = _marker_box(entry.line, marker)
        if original is None or copy is None:
            continue
        location = "figure description" if kind == "figure" else "table"
        for target, box in ((caption.page_number, original), (list_page, copy)):
            findings.append(AuditFinding(
                rule_id="P017", severity=Severity.WARNING, page=target,
                message="The same final citation appears in the caption and its list entry.",
                details={
                    "issue_type": "caption_source_repeated_in_list",
                    "caption_type": kind,
                    "bbox": format_bbox_detail(box),
                    "confidence": "medium",
                    "suggested_fix": (
                        f"If this is a source credit, move it below the {location} "
                        f"and omit it from the List of {kind.title()}s."
                    ),
                },
            ))
    return findings
