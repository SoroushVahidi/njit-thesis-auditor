"""Review independent data grids between corroborated List of Tables entries."""

from __future__ import annotations

import re
from collections.abc import Iterator
from itertools import pairwise

from njit_auditor.models import AuditFinding, Severity
from njit_auditor.pdf_models import BBox, PdfDocument, PdfPage, PdfTextLine, format_bbox_detail
from njit_auditor.pdf_table_continuations import _folio, measure_ruled_table_boxes
from njit_auditor.rules.pdf_captions import CaptionLine
from njit_auditor.rules.pdf_table_regions import TABLE_RULE_EDGE_TOLERANCE_PT
from njit_auditor.rules.pdf_toc_alignment import TocPageContext, extract_toc_logical_entry_lines

_NUMBER = re.compile(r"^(?:Table\s+)?(\d+)\.(\d+)\s+", re.I)
_VALUE = re.compile(r"[+−-]?\d+(?:[.,]\d+)*%?")
_LABEL = re.compile(r"^(?:table\b|fig(?:ure|\.)\s*\d|\(?continued\b)", re.I)


def _interior_pages(
    doc: PdfDocument, contexts: list[TocPageContext], captions: list[CaptionLine],
) -> Iterator[PdfPage]:
    """Use consecutive list entries only when both body labels confirm the folio offset."""
    entries = [
        entry for ctx in contexts if ctx.page_type == "list_of_tables"
        for entry in extract_toc_logical_entry_lines(ctx)
    ]
    if len(entries) < 2:
        return
    pages = {page.page_number: page for page in doc.pages}
    folios = {n: _folio(page) for n, page in pages.items()}
    numbered = {
        (match.groups(), folios[c.page_number]): c.page_number
        for c in captions if c.caption_type == "table" and c.context == "body"
        if (match := _NUMBER.match(c.raw_text.strip()))
    }
    listed = {entry.page_number_token for entry in entries}
    seen: set[int] = set()
    for left, right in pairwise(entries):
        a, b = _NUMBER.match(left.cleaned_text), _NUMBER.match(right.cleaned_text)
        if not a or not b or a[1] != b[1] or a[2] == b[2]:
            continue
        first, last = left.page_number_token or "", right.page_number_token or ""
        start = numbered.get((a.groups(), first))
        end = numbered.get((b.groups(), last))
        if not start or not end or not first.isdecimal() or not last.isdecimal():
            continue
        if end - start != int(last) - int(first):
            continue
        for n in range(start + 1, end):
            if (n in pages and n not in seen and folios[n] not in listed
                    and folios[n] == str(int(first) + n - start)):
                seen.add(n)
                yield pages[n]


def _data_rows(lines: list[PdfTextLine]) -> bool:
    """Require bold measure headings and repeated numeric columns beside row names."""
    rows: list[list[PdfTextLine]] = []
    for line in lines:
        if not rows or line.bbox.y0 >= rows[-1][0].bbox.y1:
            rows.append([])
        rows[-1].append(line)
    if len(rows) < 3:
        return False
    for row in rows:
        row.sort(key=lambda item: item.bbox.x0)
        if any(a.bbox.x1 >= b.bbox.x0 for a, b in pairwise(row)):
            return False
    headings, *data = rows
    if len(headings) < 2 or not all(
        _bold(line) and any(c.isalpha() for c in line.text) for line in headings
    ):
        return False
    for row in data:
        if len(row) != len(headings) + 1 or not any(c.isalpha() for c in row[0].text):
            return False
        for title, cell in zip(headings, row[1:], strict=True):
            if not _VALUE.fullmatch(cell.text.strip()):
                return False
            if min(abs(title.bbox.x0 - cell.bbox.x0),
                   abs(title.bbox.x1 - cell.bbox.x1)) > TABLE_RULE_EDGE_TOLERANCE_PT:
                return False
    return True


def _bold(line: PdfTextLine) -> bool:
    spans = [s for s in line.spans if s.text.strip()]
    return bool(spans) and all(s.bold for s in spans)


def _independent_grid(box: BBox, lines: list[PdfTextLine]) -> bool:
    above = [line for line in lines if line.bbox.y1 <= box.y0]
    below = [line for line in lines if line.bbox.y0 >= box.y1]
    if not above or not below or not above[-1].text.rstrip().endswith((".", "!", "?")):
        return False
    for neighbor in (above[-1], below[0]):
        if (_LABEL.match(neighbor.text.strip()) or _bold(neighbor)
                or not any(c.isalpha() for c in neighbor.text)):
            return False
    inside = [line for line in lines if line.bbox.y0 < box.y1 and line.bbox.y1 > box.y0]
    return all(
        box.x0 <= line.bbox.x0 and line.bbox.x1 <= box.x1
        and box.y0 <= line.bbox.y0 and line.bbox.y1 <= box.y1 for line in inside
    ) and _data_rows(inside)


def check_unlabelled_tables(
    doc: PdfDocument, contexts: list[TocPageContext], captions: list[CaptionLine],
) -> list[AuditFinding]:
    findings: list[AuditFinding] = []
    for page in _interior_pages(doc, contexts, captions):
        lines = sorted(
            (line for block in page.text_blocks for line in block.lines if line.text.strip()),
            key=lambda line: line.bbox.y0,
        )
        # Rule extraction needs the original sheet. Avoid it for prose and labelled tables.
        if any(re.match(r"^(?:table\b|\(?continued\b)", line.text.strip(), re.I)
               for line in lines):
            continue
        if sum(_bold(line) for line in lines) < 2:
            continue
        if sum(bool(_VALUE.fullmatch(line.text.strip())) for line in lines) < 4:
            continue
        for box in measure_ruled_table_boxes(doc.pdf_source, page):
            if any(g.bbox.x0 < box.x1 and g.bbox.x1 > box.x0
                   and g.bbox.y0 < box.y1 and g.bbox.y1 > box.y0 for g in page.graphic_blocks):
                continue
            if not _independent_grid(box, lines):
                continue
            findings.append(AuditFinding(
                rule_id="P017", severity=Severity.WARNING, page=page.page_number,
                message="This data grid appears to lack a numbered table title.",
                details={
                    "issue_type": "table_numbered_title_review",
                    "confidence": "medium",
                    "bbox": format_bbox_detail(box),
                    "suggested_fix": (
                        "If this is a separate table, add a numbered title above it and "
                        "update the List of Tables."
                    ),
                },
            ))
    return findings
