"""P017 title review for tables headed by a number and bare 'Continued'."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from njit_auditor.models import AuditFinding, Severity
from njit_auditor.pdf_layout import open_pdf_source
from njit_auditor.pdf_models import BBox, PdfDocument, PdfPage, PdfTextLine, format_bbox_detail
from njit_auditor.rules.pdf_caption_continuations import (
    _TOP_TEXT_RATIO,
    _horizontal,
    _lines,
    _same_style,
)
from njit_auditor.rules.pdf_captions import _page_context
from njit_auditor.rules.pdf_table_regions import (
    _TABLE_NUMBER,
    _TITLE_LABEL_RE,
    TABLE_RULE_EDGE_TOLERANCE_PT,
    TABLE_RULE_TOP_GAP_PT,
    _has_columns,
)

_LABEL = re.compile(rf"Table\s+({_TABLE_NUMBER})[.:]?\s+(.+)", re.I)


@dataclass(frozen=True)
class _TableStart:
    page: PdfPage
    label: PdfTextLine
    number: str
    continued: bool
    header: str
    top: BBox


def _starts_table(page: PdfPage) -> _TableStart | None:
    """Require a sole caption above a ruled column header and a row of data."""
    if page.page_rotation or len(page.horizontal_rules) < 2:
        return None
    lines = _lines(page)
    if not lines or lines[0].bbox.y0 > page.height * _TOP_TEXT_RATIO:
        return None
    label = lines[0]
    text = " ".join((label.text_with_separators or label.text).split())
    match = _LABEL.fullmatch(text)
    spans = [s for s in label.spans if s.text.strip()]
    if not match or not spans or not spans[0].bold or not _horizontal(label):
        return None
    body = match[2].casefold()
    continued = body == "continued"
    if continued:
        if not all(s.bold for s in spans):
            return None
    elif (
        not _TITLE_LABEL_RE.fullmatch(spans[0].text.strip())
        or body.lstrip("(").startswith("continued")
        or not any(not s.bold and any(c.isalpha() for c in s.text) for s in spans)
    ):
        return None

    top, separator = sorted(page.horizontal_rules, key=lambda rule: rule.y0)[:2]
    tol = TABLE_RULE_EDGE_TOLERANCE_PT
    if (
        abs(top.x0 - separator.x0) > tol or abs(top.x1 - separator.x1) > tol
        or not -tol <= top.y0 - label.bbox.y1 <= TABLE_RULE_TOP_GAP_PT
        or not -tol <= label.bbox.x0 - top.x0 <= TABLE_RULE_TOP_GAP_PT
        or label.bbox.x1 > top.x1 + tol
        or any(line.bbox.y0 < top.y0 for line in lines[1:])
        or _page_context(page) != "body"
    ):
        return None
    header = [line for line in lines[1:] if line.bbox.y0 < separator.y0]
    data = lines[1 + len(header):]
    if not data or data[0].bbox.y0 - separator.y1 > TABLE_RULE_TOP_GAP_PT:
        return None
    if not _has_columns(header) or not all(
        s.bold for line in header for s in line.spans if s.text.strip()
    ):
        return None
    row = [line for line in data if line.bbox.y0 - data[0].bbox.y0 <= tol]
    if not _has_columns(row) or not all(
        _horizontal(line) and top.x0 - tol <= line.bbox.x0 and line.bbox.x1 <= top.x1 + tol
        for line in header + row
    ):
        return None
    # One cell can be split into multiple PDF runs on a later page.
    signature = "".join("".join(line.text.split()) for line in header)
    # Compare label typography independently of the regular title on the first page.
    prefix = label.model_copy(update={"spans": [spans[0]]})
    return _TableStart(page, prefix, match[1], continued, signature, top)


def _follows(initial: _TableStart, current: _TableStart) -> bool:
    return (
        current.number == initial.number and current.header == initial.header
        and abs(current.top.x0 - initial.top.x0) <= TABLE_RULE_EDGE_TOLERANCE_PT
        and abs(current.top.x1 - initial.top.x1) <= TABLE_RULE_EDGE_TOLERANCE_PT
        and _same_style(current.label, initial.label)
    )


def continued_table_title_reviews(document: PdfDocument) -> list[AuditFinding]:
    """Follow contiguous pages only. Never extend the shared notes or list recognizer."""
    initial = None
    previous: PdfPage | None = None
    targets: list[tuple[PdfPage, BBox, int]] = []
    for page in document.pages:
        current = _starts_table(page)
        if current is None or not current.continued:
            initial = current
        elif (
            initial and previous is not None and page.page_number == previous.page_number + 1
            and (
                previous.original_page_index is None or page.original_page_index is None
                or page.original_page_index == previous.original_page_index + 1
            )
            and _follows(initial, current)
        ):
            targets.append((page, current.label.bbox, initial.page.page_number))
        else:
            initial = None
        previous = page

    boxes = [format_bbox_detail(box) for _, box, _ in targets]
    source = document.pdf_source
    if targets and (isinstance(source, bytes) or Path(source).is_file()):
        with open_pdf_source(source) as pdf:
            for i, (page, box, _) in enumerate(targets):
                index = page.original_page_index
                physical = pdf[index if index is not None else page.page_number - 1]
                hits = [
                    rect for rect in physical.search_for("Continued")
                    if box.x0 <= (rect.x0 + rect.x1) / 2 <= box.x1
                    and box.y0 <= (rect.y0 + rect.y1) / 2 <= box.y1
                ]
                if len(hits) == 1:
                    boxes[i] = format_bbox_detail(tuple(hits[0]))
    return [
        AuditFinding(
            rule_id="P017", severity=Severity.WARNING, page=page.page_number,
            message="Check the continuation label and repeat the original table title.",
            details={
                "issue_type": "continued_table_title_review", "triage_tier": "review",
                "initial_page": str(first), "bbox": target,
                "suggested_fix": (
                    "On each continuation page, use the table number, (Continued) and the "
                    "original table title."
                ),
            },
        )
        for (page, _, first), target in zip(targets, boxes, strict=True)
    ]
