"""Graduation dates on a structurally identified PDF title page."""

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
from njit_auditor.rules.pdf_frontmatter_structure import check_pdf_title_page_graduation_month


def _page(number: int, *texts: str) -> PdfPage:
    blocks = []
    for i, text in enumerate(texts):
        box = BBox(x0=170, x1=470, y0=90 + 30 * i, y1=104 + 30 * i)
        span = PdfTextSpan(text=text, bbox=box, font="Times", size=12)
        line = PdfTextLine(text=text, spans=[span], bbox=box)
        blocks.append(PdfTextBlock(lines=[line], text=text, bbox=box))
    return PdfPage(page_number=number, width=612, height=792, text_blocks=blocks)


def _document(date: str, *, first: str = "Synthetic abstract body") -> PdfDocument:
    return PdfDocument(path="synthetic", pages=[
        _page(1, "ABSTRACT", first),
        _page(2, "Additional abstract text"),
        _page(3, "A Dissertation Submitted to the Faculty",
              "New Jersey Institute of Technology", "Doctor of Philosophy", date),
        _page(4, "COPYRIGHT PAGE", "October 2025"),
        _page(5, "APPROVAL PAGE", "September 2025"),
    ])


@pytest.mark.parametrize("split", [False, True])
def test_p074_selects_title_after_abstract_and_anchors_exact_date(split: bool) -> None:
    doc = _document("June 2025")
    if split:
        line = doc.pages[2].text_blocks[-1].lines[0]
        line.text_with_separators = line.text
        line.text = "June2025"
        line.spans = [
            line.spans[0].model_copy(update={"text": token}) for token in ("June", "2025")
        ]
    (finding,) = check_pdf_title_page_graduation_month(doc)
    assert finding.page == 3
    assert finding.details["bbox"] == "170.0,180.0,470.0,194.0"
    assert finding.details["issue_type"] == "title_page_graduation_month_invalid"
    report = audit_findings_to_json_dict([finding], {"audit_type": "pdf"})
    assert report["findings"][0]["student_visible_problem"]


@pytest.mark.parametrize("date", ["August 2025", "December 2025", "May 2025"])
def test_p074_valid_title_overrides_unrelated_abstract_date(date: str) -> None:
    assert not check_pdf_title_page_graduation_month(_document(date, first="January 2025"))


@pytest.mark.parametrize("date", ["June", "June2025", "June 2025 edition", "June 2100"])
def test_p074_requires_standalone_date_and_supported_year(date: str) -> None:
    assert not check_pdf_title_page_graduation_month(_document(date))


def test_p074_ignores_degree_and_month_beyond_approval_boundary() -> None:
    doc = _document("June 2025")
    doc.pages[1] = _page(2, "APPROVAL PAGE")
    assert not check_pdf_title_page_graduation_month(doc)
