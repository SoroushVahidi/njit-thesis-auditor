"""P015 should distinguish a caption from a heading that starts a section."""

import pymupdf as fitz
import pytest

from njit_auditor.pdf_layout import load_pdf_layout
from njit_auditor.pdf_models import PdfDocument
from njit_auditor.rules.pdf_indentation import check_pdf_indentation

_PROSE = "Samples from each station were recorded in the field log."


def _page(
    caption: str = "Figure 2.1", *, heading: str = "", indent: int = 36,
    detached_title: bool = False,
) -> PdfDocument:
    def paragraph(top: int, offset: int) -> None:
        for i in range(4):
            page.insert_text((108 + (offset if i == 0 else 0), top + 24 * i), _PROSE)

    with fitz.open() as source:
        page = source.new_page(width=612, height=792)
        paragraph(90, 36)
        paragraph(200, 36)
        page.insert_text((108, 350), caption, fontname="hebo")
        width = fitz.get_text_length(caption, fontname="hebo", fontsize=11)
        page.insert_text((108 + width, 350), " Distribution of the recorded observations.")
        top = 395
        if heading:
            page.insert_text((108, 395), heading, fontname="hebo")
            top = 435
        elif detached_title:
            page.insert_text((108, 395), "2.1.1", fontname="hebo")
            page.insert_text((144, 395), "Field observations and records", fontname="hebo")
            top = 419
        paragraph(top, indent)
        return load_pdf_layout(source.tobytes())


@pytest.mark.parametrize("caption", ["Figure 2.1", "Figure 10.3.", "Table 7", "Table 3-2:"])
def test_caption_does_not_turn_a_later_paragraph_into_an_opening(caption: str) -> None:
    assert not check_pdf_indentation(_page(caption))


def test_title_beside_a_detached_number_is_not_an_indented_opening() -> None:
    assert not check_pdf_indentation(_page(detached_title=True, indent=0))


def test_missing_later_indent_after_caption_is_still_reported() -> None:
    (finding,) = check_pdf_indentation(_page(indent=0))
    assert finding.details["issue_type"] == "missing_later_indent"
    assert finding.details["indent_pt"] == "0.0"


def test_real_section_after_caption_still_requires_flush_opening() -> None:
    heading = "2.2 Further Observations"
    (finding,) = check_pdf_indentation(_page(heading=heading))
    assert finding.details["issue_type"] == "unexpected_opening_indent"
    assert finding.details["indent_pt"] == "36.0"
    assert not check_pdf_indentation(_page(heading=heading, indent=0))
