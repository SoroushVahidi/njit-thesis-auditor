"""Verify excess space before a bold lead within an ordinary body paragraph."""

from __future__ import annotations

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
from njit_auditor.rules.pdf_body_spacing import check_pdf_body_spacing


def _line(
    text: str, y: float, x: float = 108, right: float = 540, *, bold: bool = False,
) -> PdfTextLine:
    box = BBox(x0=x, y0=y, x1=right, y1=y + 12)
    span = PdfTextSpan(
        text=text, size=12, font="Bold" if bold else "Regular", bold=bold, bbox=box,
    )
    return PdfTextLine(text=text, bbox=box, spans=[span], baseline_y=y + 10)


def _sample(gap: float = 40) -> PdfDocument:
    y = 224 + gap
    rows = [
        _line("CHAPTER 1", 72, 286, 365, bold=True),
        _line("INTRODUCTION", 105, 270, 381, bold=True),
        _line("The teams collected several samples from the same sites", 200),
        _line("throughout the project.", 224, right=233),
        _line("Field", y, right=138, bold=True),
        _line("conditions:", y, 143, 200, bold=True),
        _line("The air temperature remained stable during the", y, 212),
        _line("measurement period and observers reported clear skies.", y + 24),
    ]
    block = PdfTextBlock(text="", lines=rows, bbox=BBox(x0=108, y0=72, x1=540, y1=500))
    page = PdfPage(page_number=1, width=612, height=792, text_blocks=[block])
    return PdfDocument(path="synthetic.pdf", pages=[page])


@pytest.mark.parametrize("gap", [36, 40, 47])
def test_measures_pitch_on_both_sides_and_marks_only_the_lead(gap: int) -> None:
    findings = check_pdf_body_spacing(_sample(gap))
    finding, = findings
    assert finding.details["issue_type"] == "extra_space_before_run_in_paragraph"
    assert finding.details["body_pitch_pt"] == "24.0"
    assert finding.details["preceding_baseline_gap_pt"] == f"{gap:.1f}"
    assert finding.details["bbox"] == f"108.0,{224 + gap}.0,200.0,{236 + gap}.0"
    assert "conditions" not in str(finding.details)
    view = build_report_view(audit_findings_to_json_dict(findings, {"audit_type": "pdf"}))
    card, = view.findings
    assert "before" in card.polished_comment.lower()
    assert "paragraph" in card.suggested_fix.lower()


@pytest.mark.parametrize("gap", [12, 24, 28, 35, 49, 96])
def test_normal_spacing_or_disconnected_regions(gap: int) -> None:
    assert not check_pdf_body_spacing(_sample(gap))


@pytest.mark.parametrize("case", [
    "number", "caption", "list", "regular", "standalone", "incomplete", "misaligned",
    "column", "unknown", "different-pitch", "unrelated-font", "reference", "rule",
])
def test_requires_evidence_of_connected_body_prose(case: str) -> None:
    doc = _sample()
    page = doc.pages[0]
    rows = page.text_blocks[0].lines
    if case in {"number", "caption", "list"}:
        rows[4].text = {"number": "1.2.3", "caption": "Figure 1.2", "list": "•"}[case]
    elif case == "regular":
        rows[4].spans[0].bold = False
    elif case == "standalone":
        rows.pop(6)
    elif case == "incomplete":
        rows[3].text = "and the remaining samples"
    elif case == "misaligned":
        rows[6].baseline_y = 278
    elif case == "column":
        rows[6].bbox.x0 = 315
    elif case == "unknown":
        rows[3].baseline_y = None
    elif case == "different-pitch":
        rows[7].baseline_y = 286
    elif case == "unrelated-font":
        rows[6].spans[0].size = 10
    elif case == "reference":
        rows[0].text = "REFERENCES"
    else:
        page.horizontal_rules.append(BBox(x0=110, x1=500, y0=246, y1=247))
    assert not check_pdf_body_spacing(doc)


def test_mixed_font_ascenders_on_the_same_baseline() -> None:
    doc = _sample()
    doc.pages[0].text_blocks[0].lines[6].bbox.y0 -= 3
    finding, = check_pdf_body_spacing(doc)
    assert finding.details["bbox"] == "108.0,264.0,200.0,276.0"


def test_separated_caption_label_and_number_do_not_open_a_paragraph() -> None:
    doc = _sample()
    rows = doc.pages[0].text_blocks[0].lines
    rows[4].text = "Table"
    rows[5].text = "3.1"
    assert not check_pdf_body_spacing(doc)
