"""P015 distinguishes separate words from a mixed-case leading term."""

import pytest

from njit_auditor.pdf_models import (
    BBox,
    PdfDocument,
    PdfPage,
    PdfTextBlock,
    PdfTextLine,
    format_bbox_detail,
)
from njit_auditor.rules.pdf_indentation import check_pdf_indentation


def _row(x: float, y: float, text: str) -> PdfTextLine:
    return PdfTextLine(text=text, spans=[], bbox=BBox(x0=x, y0=y, x1=540, y1=y + 12))


@pytest.mark.parametrize(
    ("source", "indent", "expected"),
    [
        ("where Sample values represent the average", 29, True),
        ("where Sample values represent the average", 18, True),
        ("where Sample values represent the average", 17, False),
        ("where Sample values represent the average", 0, False),
        ("mRNA values are reported separately", 29, False),
        ("The Sample values represent the average", 29, False),
        ("k = 1 is the first index in our example", 29, False),
    ],
)
def test_separate_connector_after_display(source: str, indent: float, expected: bool) -> None:
    lead = _row(108 + indent, 230, source.replace(" ", ""))
    lead.text_with_separators = source
    rows = [
        _row(108, 80, "The following model gives an estimate"),
        _row(108, 104, "of the mean for all measurements:"),
        _row(220, 165, "f(x) = kx"),
        lead,
        _row(108, 254, "over several trials at room temperature"),
        _row(108, 278, "with all sensors in their initial positions."),
    ]
    block = PdfTextBlock(text="", lines=rows, bbox=BBox(x0=108, y0=80, x1=540, y1=290))
    page = PdfPage(page_number=1, width=612, height=792, text_blocks=[block])
    findings = check_pdf_indentation(PdfDocument(path="layout.pdf", pages=[page]))
    if expected:
        finding, = findings
        assert finding.details["issue_type"] == "unexpected_indent_on_continuation_line"
        assert finding.details["bbox"] == format_bbox_detail(lead.bbox)
    else:
        assert not findings
