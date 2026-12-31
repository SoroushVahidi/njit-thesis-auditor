"""Synthetic controls for visually bounded table rows and imported vector figures."""

from pathlib import Path

import pymupdf as fitz
import pytest

from njit_auditor.pdf_layout import load_pdf_layout
from njit_auditor.rules.pdf_body_spacing import check_pdf_body_spacing
from njit_auditor.rules.pdf_figure_table_layout import check_pdf_figure_table_layout
from njit_auditor.rules.pdf_font_compliance import check_pdf_font_compliance
from njit_auditor.rules.pdf_table_regions import table_regions
from njit_auditor.rules.pdf_unnumbered_bold_heading import check_pdf_unnumbered_bold_heading


@pytest.mark.parametrize("continued", [False, True])
def test_table_cells_are_excluded_but_prose_still_warns(
    tmp_path: Path, continued: bool,
) -> None:
    path = tmp_path / "table.pdf"
    with fitz.open() as pdf:
        first = pdf.new_page(width=612, height=792)
        first.insert_text((108, 145), "CHAPTER 1")
        page = pdf.new_page(width=612, height=792)
        if continued:
            page.insert_text((108, 140), "Table B.2 (Continued)", fontname="tibo", fontsize=12)
        else:
            page.insert_text((108, 140), "Table B.2", fontname="tibo", fontsize=12)
            page.insert_text((160, 140), "Sample Table Title", fontname="tiro", fontsize=12)
        for y in (152, 174, 417):
            page.draw_line((108, y), (540, y), width=0.7)
        page.insert_text((108, 167), "Feature", fontname="tiro", fontsize=10)
        page.insert_text((271, 167), "Evaluation", fontname="tiro", fontsize=10)
        for y in range(210, 394, 13):
            page.insert_text((108, y), "Selected Measurement Group", fontname="tibo", fontsize=10)
            page.insert_text(
                (271, y), "Sample observations from the experiment", fontname="tiro", fontsize=10,
            )
        outside = pdf.new_page(width=612, height=792)
        for y in range(210, 394, 13):
            outside.insert_text(
                (108, y), "Ordinary tightly spaced synthetic prose outside the table.",
                fontname="tiro", fontsize=10,
            )
        pdf.save(path)

    layout = load_pdf_layout(str(path))
    assert len(table_regions(layout.pages[1])) == 1
    assert not table_regions(layout.pages[2])
    assert [f.page for f in check_pdf_body_spacing(layout)] == [3]
    assert [f.page for f in check_pdf_font_compliance(layout)] == [3]


def test_ruled_table_heading_exclusion_keeps_genuine_heading_warning_from_control() -> None:
    from test_p086_unnumbered_bold_heading import (
        _block,
        _bold_line,
        _doc,
        _following_body,
        _page,
        _regular_line,
        _run_in_row,
    )

    from njit_auditor.pdf_models import BBox

    title = _bold_line("Table B.2 (Continued)", x0=108, x1=251, y0=170, y1=182)
    header_left = _regular_line("Mode", x0=108, x1=142, y0=200, y1=212)
    header_right = _regular_line("Outcome", x0=290, x1=351, y0=200, y1=212)
    lead, tail = _run_in_row(
        "Synthetic Comparison Discussion Heading", "regular continuation on the same row",
        y0=240, y1=252,
    )
    page = _page(
        12, _block(title), _block(header_left), _block(header_right),
        _block(lead, tail, *_following_body(264)),
    )
    doc = _doc(page)
    false_heading = check_pdf_unnumbered_bold_heading(doc)
    assert any(f.details["bbox"] == "108.0,240.0,280.0,252.0" for f in false_heading)

    page.horizontal_rules = [BBox(x0=108, y0=y, x1=540, y1=y) for y in (190, 219, 314)]
    control, continuation = _run_in_row(
        "Synthetic Interpretation Discussion Heading", "regular continuation on the same row",
        y0=360, y1=372,
    )
    page.text_blocks.append(_block(control, continuation, *_following_body(384)))
    findings = check_pdf_unnumbered_bold_heading(doc)
    assert [f.details["bbox"] for f in findings] == ["108.0,360.0,280.0,372.0"]


@pytest.mark.parametrize(
    "caption_y, expected", [(277, []), (120, ["figure_caption_not_below_body"])],
)
def test_imported_vector_figure_preserves_caption_order_detection(
    tmp_path: Path, caption_y: int, expected: list[str],
) -> None:
    path = tmp_path / "figure.pdf"
    with fitz.open() as vector, fitz.open() as pdf:
        art = vector.new_page(width=200, height=80)
        art.draw_rect(fitz.Rect(12, 10, 75, 58), color=(0.0, 0.0, 0.0))
        art.draw_circle((154, 47), 23, color=(0.0, 0.0, 0.0))
        page = pdf.new_page(width=612, height=792)
        page.show_pdf_page(fitz.Rect(174, 150, 474, 270), vector)
        page.insert_text(
            (108, caption_y), "Figure 1.1 A synthetic drawing with two shapes.",
            fontname="tiro",
        )
        if not expected:
            page.insert_text((170, 310), "x = a + b", fontname="tiro")
            page.insert_text((170, 331), "A neighboring line of comparable width", fontname="tiro")
        pdf.save(path)

    doc = load_pdf_layout(str(path))
    assert len(doc.pages[0].vector_graphics) == 1
    assert [f.details["issue_type"] for f in check_pdf_figure_table_layout(doc)] == expected


def test_borderless_landscape_table_stops_before_following_prose(tmp_path: Path) -> None:
    path = tmp_path / "landscape-table.pdf"
    with fitz.open() as document:
        page = document.new_page(width=792, height=612)
        page.insert_text((108, 115), "Table 2.1", fontname="tibo", fontsize=12)
        page.insert_text((166, 115), "Synthetic Measurement Summary", fontname="tiro")
        for y in (136, 151, 181):
            page.insert_text((108, y), "Row Label", fontsize=10)
            page.insert_text((272, y), "Measured Value", fontsize=10)
        page.insert_text((272, 166), "A wrapped cell", fontsize=10)
        for y in range(196, 336, 12):
            page.insert_text((108, y), "Ordinary tightly spaced synthetic prose remains visible.",
                             fontsize=10, fontname="tiro")
        document.save(path)
    layout = load_pdf_layout(str(path))
    regions = table_regions(layout.pages[0])
    assert len(regions) == 1
    assert 181 < regions[0].y1 < 196
    assert [f.page for f in check_pdf_body_spacing(layout)] == [1]
    assert [f.page for f in check_pdf_font_compliance(layout)] == [1]


def test_aligned_prose_without_table_title_has_no_table_region(tmp_path: Path) -> None:
    path = tmp_path / "aligned-prose.pdf"
    with fitz.open() as document:
        page = document.new_page()
        for y in (140, 154, 168, 182):
            page.insert_text((108, y), "Aligned text on the left", fontsize=10)
            page.insert_text((272, y), "Aligned text on the right", fontsize=10)
        document.save(path)
    assert not table_regions(load_pdf_layout(str(path)).pages[0])


def test_table_font_minimum_does_not_hide_small_cell_text(tmp_path: Path) -> None:
    path = tmp_path / "table-font.pdf"
    with fitz.open() as document:
        page = document.new_page(width=612, height=792)
        page.insert_text((108, 140), "Table 3.1", fontname="tibo", fontsize=12)
        page.insert_text((165, 140), "Synthetic Results Summary", fontname="tiro")
        for y in (151, 177, 248):
            page.draw_line((108, y), (540, y))
        page.insert_text((111, 169), "Sample Label", fontsize=10)
        page.insert_text((271, 169), "Reference Value", fontsize=10)
        page.insert_text((111, 195), "Ordinary cell text", fontsize=9)
        page.insert_text((271, 195), "Ordinary cell text", fontsize=10)
        document.save(path)
    findings = check_pdf_font_compliance(load_pdf_layout(str(path)))
    assert [f.details["issue_type"] for f in findings] == ["possible_table_font_size_issue"]


@pytest.mark.parametrize(
    ("math_font", "script_baseline", "expect_script"),
    [
        ("NewTXMI", 201.7, True),
        ("CMMI10", 197.0, True),
        ("Times-Roman", 201.7, False),
        ("NewTXMI", 200.0, False),
    ],
)
def test_roman_math_script_exemption_requires_baseline_and_font_evidence(
    math_font: str, script_baseline: float, expect_script: bool,
) -> None:
    from njit_auditor.pdf_models import BBox, PdfTextLine, PdfTextSpan
    from njit_auditor.rules.pdf_font_compliance import _is_table_math_script

    nucleus = PdfTextSpan(
        text="x", font=math_font, size=11, baseline_y=200,
        bbox=BBox(x0=108, y0=191, x1=115, y1=202),
    )
    script = PdfTextSpan(
        text="mode", font="Times-Roman", size=8, baseline_y=script_baseline,
        bbox=BBox(x0=115, y0=script_baseline - 6, x1=132, y1=script_baseline + 2),
    )
    line = PdfTextLine(
        text="xmode", spans=[nucleus, script],
        bbox=BBox(x0=108, y0=191, x1=132, y1=204),
    )
    assert _is_table_math_script(script, line) is expect_script


@pytest.mark.parametrize(
    ("center", "bold", "description", "intervening", "expected"),
    [
        (260, True, ". Synthetic assembly sequence.", False, True),
        (306, True, ". Synthetic assembly sequence.", False, False),
        (305, True, ". Synthetic assembly sequence.", False, True),
        (324, True, ". Synthetic assembly sequence.", False, False),
        (260, False, ". Synthetic assembly sequence.", False, False),
        (260, True, " shows the assembly sequence.", False, False),
        (260, True, ". Synthetic assembly sequence.", True, False),
    ],
)
def test_numbered_scheme_measures_only_its_own_image(
    tmp_path: Path, center: int, bold: bool, description: str, intervening: bool, expected: bool,
) -> None:
    path = tmp_path / "scheme.pdf"
    with fitz.open() as pdf:
        page = pdf.new_page(width=612, height=792)
        image = fitz.Pixmap(fitz.csRGB, (0, 0, 200, 100), False)
        image.clear_with(80)
        page.insert_image(fitz.Rect(center - 100, 150, center + 100, 250), pixmap=image)
        if intervening:
            page.insert_text((108, 275), "A different paragraph separates the objects.")
        end = 108 + fitz.get_text_length("Scheme 2.1", fontname="tibo", fontsize=12)
        page.insert_text((108, 305), "Scheme 2.1", fontname="tibo" if bold else "tiro", fontsize=12)
        page.insert_text((end, 305), description, fontname="tiro", fontsize=12)
        pdf.save(path)
    results = check_pdf_figure_table_layout(load_pdf_layout(str(path)))
    if not expected:
        assert not results
        return
    (result,) = results
    assert result.details["issue_type"] == "figure_body_not_centered"
    assert result.details["bbox"] == result.details["body_bbox"]
    assert result.details["bbox"] != result.details["caption_bbox"]
    assert "Figure 2.1" not in result.details["suggested_fix"]
