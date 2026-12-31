"""P011 retains the margin warning when a display pushes its number down."""

import pytest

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
from njit_auditor.student_cards import margin_presentation, student_fix


def _block(y: float, left: float, right: float, text: str) -> PdfTextBlock:
    box = BBox(x0=left, y0=y, x1=right, y1=y + 12)
    span = PdfTextSpan(text=text, font="CMR12", bbox=box)
    line = PdfTextLine(text=text, bbox=box, spans=[span])
    return PdfTextBlock(lines=[line], text=text, bbox=box)


def _display(number: str, case: str = "") -> PdfDocument:
    text = "u = v + w"
    if case == "prose":
        text = "Let u = v + w"
    if case == "no_relation":
        text = "u + v + w"
    expression = _block(210, 108, 560, text)
    expression.lines[0].spans = [
        PdfTextSpan(text=text[:-5], font="CMR12", bbox=BBox(x0=108, y0=210, x1=158, y1=222)),
        PdfTextSpan(
            text=text[-5:],
            font="CMR12" if case == "plain" else "ABCDEF+CMMI12",
            bbox=BBox(x0=158, y0=210, x1=560, y1=222),
        ),
    ]
    edge = 510 if case == "offset" else 540
    label = _block(235 if case == "far" else 234, edge - 25, edge, number)
    blocks = [expression, label]
    if case == "no_label":
        blocks.pop()
    elif case == "mixed":
        blocks.append(_block(290, 108, 564, "Continuation of body prose"))
    elif case == "inline":
        expression.lines.insert(0, _block(195, 108, 412, "A body paragraph").lines[0])
    elif case == "intervening":
        blocks.insert(1, _block(222, 108, 410, "Unrelated line"))
    elif case == "references":
        blocks.insert(0, _block(120, 222, 420, "REFERENCES"))
    page = PdfPage(page_number=1, width=612, height=792, text_blocks=blocks)
    return PdfDocument(path="synthetic.pdf", pages=[page])


@pytest.mark.parametrize("number", ["(B.2)", "(3.14)", "(7)"])
def test_numbered_display_gets_two_line_advice(number: str) -> None:
    (finding,) = run_pdf_margin_rule(_display(number))
    assert finding.details["margin_content_kind"] == "display_equation"
    report = audit_findings_to_json_dict([finding], {"audit_type": "pdf"})
    (card,) = build_report_view(report).findings
    assert card.has_highlight
    for fix in (
        card.suggested_fix,
        student_fix(report["findings"][0]),
        report["findings"][0]["details"]["suggested_fix"],
    ):
        assert "equation" in fix and "two lines" in fix
    (without,) = run_pdf_margin_rule(_display(number, "no_label"))
    for key, value in without.details.items():
        if key not in {"margin_content_kind", "suggested_fix"}:
            assert finding.details[key] == value


@pytest.mark.parametrize(
    "case",
    [
        "plain",
        "prose",
        "no_relation",
        "offset",
        "far",
        "no_label",
        "mixed",
        "inline",
        "intervening",
        "references",
        "not_number",
    ],
)
def test_generic_overflow_keeps_its_own_advice(case: str) -> None:
    (finding,) = run_pdf_margin_rule(_display("Note" if case == "not_number" else "(2.1)", case))
    assert finding.rule_id == "P011" and finding.details["side"] == "right_margin"
    assert finding.details["affected_line_count"] == ("2" if case == "mixed" else "1")
    assert finding.details["margin_content_kind"] == (
        "references_hanging_indent" if case == "references" else "text_paragraph"
    )
    assert "equation" not in finding.details["suggested_fix"]


def test_combined_card_keeps_equation_advice_on_its_own_side() -> None:
    model = _display("(2.1)")
    model.pages[0].text_blocks.append(_block(300, 80, 510, "Body paragraph"))
    details = [finding.details for finding in run_pdf_margin_rule(model)]
    assert len(details) == 2
    for representative in details:
        fix = margin_presentation(representative, details)["student_fix"]
        assert "For the right margin, split the equation across two lines" in fix
        assert "For the left margin, adjust" in fix
