"""Private-text-free cases for a confirmed Level 3 subtitle."""

import pytest

from njit_auditor.pdf_models import (
    BBox,
    PdfDocument,
    PdfPage,
    PdfTextBlock,
    PdfTextLine,
    PdfTextSpan,
)
from njit_auditor.polished_comments import resolve_suggested_fix_for_display
from njit_auditor.report_outputs import audit_findings_to_json_dict
from njit_auditor.rules.pdf_heading_levels import check_pdf_heading_level_styles

_ISSUE = "level3_subtitle_initial_lowercase"


def _block(text: str, y: float, left: float, right: float, bold: bool = True) -> PdfTextBlock:
    box = BBox(x0=left, x1=right, y0=y, y1=y + 12)
    span = PdfTextSpan(text=text, font="Test", size=12, bold=bold, bbox=box)
    line = PdfTextLine(text=text, spans=[span], bbox=box)
    return PdfTextBlock(text=text, lines=[line], bbox=box)


def _document(
    *, word: str = "testing", separator: str = ":", number: str = "1.2.3",
    folio: str = "2", heading: str = "TABLE OF CONTENTS", listed_suffix: str = "",
    bold: bool = True, y: float = 300,
) -> PdfDocument:
    prefix = "Synthetic methods" + separator
    suffix = "new samples"
    text = f"{prefix} {word} {suffix}"
    toc = PdfPage(page_number=1, width=612, height=792, text_blocks=[
        _block(heading, 70, 200, 448),
        _block(f"{number} {text}{listed_suffix} ....... {folio}", 180, 108, 540, False),
    ])
    start = PdfPage(page_number=2, width=612, height=792, text_blocks=[
        _block("CHAPTER 1 INTRODUCTION", 70, 200, 448),
    ])
    title = _block(text, y, 150, 390, bold)
    title.lines[0].spans = [
        _block(prefix, y, 150, 250, bold).lines[0].spans[0],
        _block(word, y, 255, 300, bold).lines[0].spans[0],
        _block(suffix, y, 305, 390, bold).lines[0].spans[0],
    ]
    body = PdfPage(page_number=3, width=612, height=792, text_blocks=[
        _block(number, y, 108, 136), title, _block("2", 750, 315, 325, False),
    ])
    return PdfDocument(path="synthetic", pages=[toc, start, body])


@pytest.mark.parametrize("y", [81, 300])
def test_listed_level_three_colon_targets_subtitle_only(y: float) -> None:
    (finding,) = check_pdf_heading_level_styles(_document(y=y))
    assert finding.details["issue_type"] == _ISSUE
    assert finding.details["bbox"] == f"255.0,{y:.1f},300.0,{y + 12:.1f}"
    assert finding.rule_id == "P027" and finding.page == 3
    report = audit_findings_to_json_dict([finding], {"audit_type": "pdf"})
    assert report["findings"][0]["student_visible_problem"]
    assert "after the colon" in resolve_suggested_fix_for_display("P027", _ISSUE)


@pytest.mark.parametrize("doc", [
    _document(word="Testing"), _document(word="NASA"), _document(word="pH"),
    _document(word="eBay"), _document(word="a"), _document(word="x-axis"),
    _document(separator=";"), _document(separator="—"), _document(number="1.2"),
    _document(number="1.2.3.4"), _document(folio="3"), _document(listed_suffix=" extra"),
    _document(heading="LIST OF FIGURES"), _document(bold=False),
])
def test_subtitle_requires_exact_level_title_folio_and_plain_word(doc: PdfDocument) -> None:
    assert not [f for f in check_pdf_heading_level_styles(doc) if f.details["issue_type"] == _ISSUE]
