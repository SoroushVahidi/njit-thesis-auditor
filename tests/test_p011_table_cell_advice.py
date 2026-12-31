"""P011 wording for overflow in cells below an in-bounds table title."""

from __future__ import annotations

import pytest

from njit_auditor.models import AuditFinding
from njit_auditor.pdf_models import (
    BBox,
    PdfDocument,
    PdfPage,
    PdfTextBlock,
    PdfTextLine,
    PdfTextSpan,
)
from njit_auditor.report_outputs import audit_findings_to_json_dict
from njit_auditor.report_view import build_report_view
from njit_auditor.rules.pdf_margins import run_pdf_margin_rule
from njit_auditor.student_cards import student_fix


def _row(text: str, y: float, left: float, right: float) -> PdfTextBlock:
    box = BBox(x0=left, y0=y, x1=right, y1=y + 10)
    line = PdfTextLine(text=text, bbox=box, spans=[PdfTextSpan(text=text, bbox=box)])
    return PdfTextBlock(text=text, bbox=box, lines=[line])


def _page(number: str = "2.1", *, inset: bool = False) -> PdfPage:
    title = _row("Table" + number + "Seasonal readings", 100, 108, 270)
    title.lines[0].spans = [
        PdfTextSpan(text="Table", bold=True, bbox=BBox(x0=108, y0=100, x1=138, y1=110)),
        PdfTextSpan(text=number, bold=True, bbox=BBox(x0=141, y0=100, x1=155, y1=110)),
        PdfTextSpan(text="Seasonal readings", bbox=BBox(x0=160, y0=100, x1=270, y1=110)),
    ]
    wrap = _row("on the coast", 112, 108, 190)
    title.lines.extend(wrap.lines)
    title.bbox.y1 = 122
    title.text += " " + wrap.text
    return PdfPage(
        page_number=1,
        width=612,
        height=792,
        text_blocks=[
            title,
            _row("Interval", 140, 170, 210),
            _row("Average", 140, 492, 536),
            _row("Spring", 170, 170, 210),
            _row("Measured value", 170, 492, 560),
        ],
        horizontal_rules=[
            BBox(x0=153 if inset else 108, x1=570, y0=130, y1=131),
            BBox(x0=108, x1=570, y0=160, y1=161),
            BBox(x0=108, x1=570, y0=190, y1=191),
        ],
    )


def _finding(page: PdfPage) -> AuditFinding:
    (finding,) = run_pdf_margin_rule(PdfDocument(path="synthetic.pdf", pages=[page]))
    assert finding.rule_id == "P011"
    assert finding.details["side"] == "right_margin"
    return finding


@pytest.mark.parametrize(("number", "inset"), [("2.1", False), ("A.3", True)])
def test_overflow_only_in_cells_gets_table_advice(number: str, inset: bool) -> None:
    page = _page(number, inset=inset)
    finding = _finding(page)
    assert finding.details["margin_content_kind"] == "table_layout"
    report = audit_findings_to_json_dict([finding], {"audit_type": "pdf"})
    (card,) = build_report_view(report).findings
    assert card.has_highlight and "table" in card.suggested_fix.lower()
    assert "column width" in student_fix(report["findings"][0])
    page.horizontal_rules.clear()
    prose = _finding(page)
    for key, value in prose.details.items():
        if key not in {"margin_content_kind", "suggested_fix"}:
            assert finding.details[key] == value


@pytest.mark.parametrize(
    "case",
    ["no_title", "bad_label", "missing_border", "single_header", "outside", "mixed", "toc"],
)
def test_table_advice_requires_one_confirmed_table_for_the_whole_group(case: str) -> None:
    page = _page("Results" if case == "bad_label" else "3")
    if case == "no_title":
        page.text_blocks.pop(0)
    elif case == "missing_border":
        page.horizontal_rules.pop()
    elif case == "single_header":
        page.text_blocks.pop(1)
    elif case == "outside":
        page.text_blocks[-1] = _row("Prose", 200, 108, 560)
    elif case == "mixed":
        page.text_blocks.append(_row("Prose", 200, 108, 560))
    elif case == "toc":
        page.text_blocks.insert(0, _row("TABLE OF CONTENTS", 80, 218, 390))
    finding = _finding(page)
    assert finding.details["margin_content_kind"] == (
        "toc_entry" if case == "toc" else "text_paragraph"
    )
    assert finding.details["affected_line_count"] == ("2" if case == "mixed" else "1")


def test_vertical_cell_overflow_does_not_get_width_advice() -> None:
    page = _page()
    page.height = 232
    page.text_blocks[-1] = _row("Value", 170, 492, 535)
    (finding,) = run_pdf_margin_rule(PdfDocument(path="synthetic.pdf", pages=[page]))
    assert finding.details["side"] == "bottom_margin"
    assert finding.details["margin_content_kind"] == "text_paragraph"


def test_table_and_prose_on_different_sides_get_independent_advice() -> None:
    page = _page()
    page.text_blocks.append(_row("Body paragraph", 220, 88, 290))
    findings = run_pdf_margin_rule(PdfDocument(path="synthetic.pdf", pages=[page]))
    assert {f.details["side"]: f.details["margin_content_kind"] for f in findings} == {
        "left_margin": "text_paragraph",
        "right_margin": "table_layout",
    }
