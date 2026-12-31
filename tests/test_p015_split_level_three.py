"""A detached bold level-three number can still identify an opening paragraph."""

from __future__ import annotations

import pytest

from njit_auditor.pdf_models import (
    BBox,
    PdfDocument,
    PdfPage,
    PdfTextBlock,
    PdfTextLine,
    PdfTextSpan,
    format_bbox_detail,
)
from njit_auditor.rules.pdf_indentation import check_pdf_indentation


def _row(x: float, y: float, text: str, bold: bool) -> PdfTextLine:
    box = BBox(x0=x, y0=y, x1=x + 5 * len(text), y1=y + 12)
    span = PdfTextSpan(text=text, size=12, bold=bold, bbox=box)
    return PdfTextLine(text=text, bbox=box, spans=[span])


def _section(y: float, *, wrap: bool = False, indent: float = 30) -> list[PdfTextLine]:
    rows = [_row(108, y, "2.3.4", True), _row(150, y, "Sample handling", True)]
    if wrap:
        rows.append(_row(260, y, "and storage", True))
        y += 14
        rows.append(_row(150, y, "conditions", True))
    return rows + [
        _row(108 + indent, y + 24, "The samples were collected during spring and", False),
        _row(108, y + 48, "stored in individual containers for the later", False),
        _row(108, y + 72, "comparison of measurement methods.", False),
    ]


def _check(rows: list[PdfTextLine]) -> list:
    block = PdfTextBlock(text="", lines=rows, bbox=BBox(x0=108, y0=100, x1=540, y1=620))
    page = PdfPage(page_number=1, width=612, height=792, text_blocks=[block])
    return check_pdf_indentation(PdfDocument(path="example.pdf", pages=[page]))


def test_opening_paragraphs_after_split_headings_share_one_page_warning() -> None:
    rows = _section(150, wrap=True) + _section(350)
    finding, = _check(rows)
    assert finding.details["issue_type"] == "unexpected_opening_indent"
    assert finding.details["highlight_bboxes"].split(" | ") == [
        format_bbox_detail(rows[4].bbox), format_bbox_detail(rows[-3].bbox),
    ]


@pytest.mark.parametrize("case", ["level-four", "normal", "flush", "gap", "body", "short"])
def test_require_bold_detached_heading_and_indented_opening(case: str) -> None:
    rows = _section(150, indent=0 if case == "flush" else 30)
    if case == "level-four":
        rows[0].text = "2.3.4.1"
    if case == "normal":
        rows[1].spans[0].bold = False
    if case == "gap":
        rows = rows[:2] + _section(250)[2:]
    if case == "body":
        rows[0].text = "2.3"
    if case == "short":
        rows.pop()
    assert not [f for f in _check(rows) if f.details["issue_type"] == "unexpected_opening_indent"]
