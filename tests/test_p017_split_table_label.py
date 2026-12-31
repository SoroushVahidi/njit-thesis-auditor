"""Structural ownership of titles printed beside a separate table label."""

import pytest

from njit_auditor.pdf_models import (
    BBox,
    PdfDocument,
    PdfPage,
    PdfTextBlock,
    PdfTextLine,
    PdfTextSpan,
)
from njit_auditor.rules.pdf_captions import check_pdf_captions, detect_caption_lines


def _line(
    text: str, x: int, y: int, *, bold: bool = False, glued: bool = False,
) -> PdfTextLine:
    box = BBox(x0=x, y0=y, x1=x + 5 * len(text), y1=y + 12)
    span = PdfTextSpan(
        text=text, size=12, font="Times-Bold" if bold else "Times-Roman", bold=bold, bbox=box,
    )
    return PdfTextLine(
        text=text.replace(" ", "") if glued else text,
        text_with_separators=text if glued else None,
        spans=[span], bbox=box, baseline_y=y + 10,
    )


def _document(case: str) -> PdfDocument:
    label = _line("Table 4.2", 108, 144, bold=case != "regular", glued=True)
    phrase = "Average monthly rainfall estimates for remote monitoring"
    if case == "correct":
        phrase = "Average Monthly Rainfall Estimates for Remote Monitoring"
    if case == "sentence":
        phrase = "Field results. Several stations reported different values"
    if case == "reference":
        phrase = "compares the monthly rainfall estimates across stations"
    first = _line(phrase, 165, 147 if case == "baseline" else 144, glued=True)
    last = _line("Stations" if case == "correct" else "stations.", 108, 158)
    if case == "note":
        last = _line("Note: stations.", 108, 158)
    if case == "loose":
        last = _line("stations.", 108, 162)
    if case == "cell":
        last = _line("stations.", 108, 178)
    header = [_line("Date", 108, 181), _line("Mean", 300, 181)]
    if case == "prose":
        header.pop()
    rows = [label, first, last, *header, _line("April", 108, 206), _line("May", 300, 206)]
    if case == "parallel":
        rows.insert(3, _line("Sidebar", 390, 158))
    if case == "list":
        rows.append(_line("LIST OF TABLES", 220, 80, bold=True))
    rules = [BBox(x0=108, x1=504, y0=y, y1=y + 1) for y in (169, 200, 224)]
    if case == "loose":
        rules[0].y0, rules[0].y1 = 174, 175
    if case == "unruled":
        rules.pop()
    if case == "misaligned":
        rules[0].x0 = 165
    block = PdfTextBlock(lines=rows, bbox=BBox(x0=108, y0=80, x1=504, y1=224), text="")
    page = PdfPage(
        page_number=1, width=612, height=792, text_blocks=[block], horizontal_rules=rules,
    )
    return PdfDocument(path="synthetic.pdf", pages=[page])


def test_title_case_and_period_use_distinct_targets() -> None:
    document = _document("wrapped")
    assert not detect_caption_lines(document)
    results = check_pdf_captions(document)
    assert len(results) == 2
    findings = {f.details["issue_type"]: f for f in results}
    case = findings["possible_title_case_issue"]
    assert case.details["title_case_corrected"] == (
        "Average Monthly Rainfall Estimates for Remote Monitoring Stations."
    )
    assert case.details["bbox"].startswith("165.0,144.0,")
    assert findings["unexpected_terminal_period"].details["bbox"] == "108.0,158.0,153.0,170.0"


@pytest.mark.parametrize("case", [
    "correct", "unruled", "misaligned", "prose", "parallel", "baseline", "regular",
    "loose", "sentence", "reference", "note", "list",
])
def test_incomplete_or_competing_title_evidence(case: str) -> None:
    assert not check_pdf_captions(_document(case))


def test_cell_punctuation_below_the_top_rule_is_not_part_of_the_title() -> None:
    finding, = check_pdf_captions(_document("cell"))
    assert finding.details["issue_type"] == "possible_title_case_issue"
    assert "stations" not in finding.details["title_case_context"]


def test_material_between_title_and_border_prevents_ownership() -> None:
    document = _document("cell")
    page = document.pages[0]
    extra = _line("Other heading", 108, 157)
    page.text_blocks.append(PdfTextBlock(lines=[extra], text=extra.text, bbox=extra.bbox))
    assert not check_pdf_captions(document)


def test_a_cell_with_ink_above_the_rule_does_not_supply_punctuation() -> None:
    document = _document("wrapped")
    document.pages[0].text_blocks[0].lines[2].baseline_y = 170
    assert not check_pdf_captions(document)
