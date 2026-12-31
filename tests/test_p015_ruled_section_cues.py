"""Closed table cells do not introduce a new section in nearby prose."""

from pathlib import Path

import pymupdf as fitz
import pytest

from njit_auditor.pdf_layout import load_pdf_layout
from njit_auditor.pdf_table_continuations import measure_ruled_table_boxes
from njit_auditor.rules.pdf_indentation import check_pdf_indentation


def _paragraph(page: fitz.Page, y: int, indent: float) -> None:
    for i, text in enumerate((
        "The opening words describe an ordinary sequence of measurements",
        "and the next line provides sufficient context for the paragraph",
        "before the final line completes the example in the main text.",
    )):
        page.insert_text((108 + (indent if not i else 0), y + i * 20), text, fontsize=11)


@pytest.mark.parametrize("case, expected", [
    ("closed", False),
    ("caption", False),
    ("outside", True),
    ("also_heading", True),
    ("open", True),
    ("unruled", True),
    ("edge", True),
])
def test_decimal_measurement_is_not_a_heading_when_owned_by_a_table(
    tmp_path: Path, case: str, expected: bool,
) -> None:
    path = tmp_path / "cells.pdf"
    with fitz.open() as doc:
        page = doc.new_page(width=612, height=792)
        _paragraph(page, 110, 0)
        if case == "caption":
            page.insert_text((108, 180), "Table 2.1 Sample Measurements")
        if case != "unruled":
            for y in [195, 225, 255]:
                page.draw_line((108, y), (504, y))
            if case != "open":
                for x in [108, 300, 504]:
                    page.draw_line((x, 195), (x, 255))
        page.insert_text((120, 215), "Value")
        page.insert_text((310, 215), "Group")
        page.insert_text((310, 245), "Blue")
        page.insert_text(
            (100 if case == "edge" else 120, 280 if case == "outside" else 245), "2.5 units"
        )
        if case == "also_heading":
            page.insert_text((108, 280), "3.2 Synthesis", fontname="hebo")
        _paragraph(page, 325, 36)
        doc.save(path)
    model = load_pdf_layout(str(path))
    tables = measure_ruled_table_boxes(model.pdf_source, model.pages[0])
    assert bool(tables) == (case not in {"open", "unruled"})
    findings = check_pdf_indentation(model)
    assert [f.details["issue_type"] for f in findings] == (
        ["unexpected_opening_indent"] if expected else []
    )


def test_split_decimal_inside_a_cell_is_not_a_section_number() -> None:
    from njit_auditor.pdf_models import BBox, PdfPage, PdfTextBlock, PdfTextLine
    from njit_auditor.rules.pdf_indentation import _find_split_heading_following_paragraph_indices

    def line(x: float, y: float, text: str) -> PdfTextLine:
        return PdfTextLine(text=text, bbox=BBox(x0=x, x1=x + 36, y0=y, y1=y + 11))

    number = line(120, 200, "1.4")
    title = line(175, 200, "Amount")
    box = BBox(x0=108, x1=500, y0=180, y1=230)
    block = PdfTextBlock(lines=[number, title], bbox=box, text="")
    page = PdfPage(page_number=1, width=612, height=792, text_blocks=[block])
    paragraphs = [[line(108, 150, "Earlier prose")], [line(108, 250, "Later prose")]]
    assert _find_split_heading_following_paragraph_indices(page, paragraphs) == {1}
    assert not _find_split_heading_following_paragraph_indices(page, paragraphs, (box,))
