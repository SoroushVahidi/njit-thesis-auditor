"""P067 continuation evidence must establish a distinct, ordered subsection."""

from pathlib import Path

import fitz
import pytest

from njit_auditor.pdf_layout import load_pdf_layout
from njit_auditor.pdf_models import PdfDocument
from njit_auditor.rules.pdf_biosketch_publication_ordering import (
    check_pdf_biosketch_publication_ordering,
)


def _document(
    tmp_path: Path, years: tuple[int, ...], *, variant: str = "",
) -> PdfDocument:
    path = tmp_path / "synthetic.pdf"
    with fitz.open() as doc:
        first = doc.new_page(width=612, height=792)
        first.insert_text((200, 94), "BIOGRAPHICAL SKETCH", fontsize=14)
        if variant != "no_parent":
            first.insert_text((108, 180), "Publications and Presentations:", fontname="hebo")
        first.insert_text((108, 212), "Publications:", fontname="hebo")
        first.insert_text((108, 238), "Synthetic study of river dynamics, sample journal, 2010.")
        if variant == "gap":
            doc.new_page()
        page = doc.new_page(width=612, height=792)
        page.insert_text((108, 90), "Previous publication, synthetic journal, 2012.")
        if variant == "different_section":
            page.insert_text((108, 108), "EDUCATION", fontname="hebo")
        page.insert_text(
            (108, 130), "Presentations:", fontname="helv" if variant == "regular" else "hebo",
        )
        y = 160
        for index, year in enumerate(years):
            x = 240 if variant == "columns" and index == 1 else 108
            lead = "Synthetic speaker, Example study of river dynamics,"
            if variant == "ambiguous" and index == 1:
                lead += " 2009,"
            if variant == "url" and index == 1:
                lead += " https://example.invalid"
            if variant == "prose":
                lead = "A collection of projects included research"
            page.insert_text((x, y), lead)
            page.insert_text((x, y + 13), f"at the annual synthetic conference, {year}.")
            y += 26 if variant == "compact" else 39
        doc.save(path)
    return load_pdf_layout(str(path))


def test_continuation_is_located_at_its_own_heading_and_inverted_pair(tmp_path: Path) -> None:
    doc = _document(tmp_path, (2021, 2017, 2020, 2022))
    finding, = check_pdf_biosketch_publication_ordering(doc)
    assert finding.page == 2
    assert finding.rule_id == "P067"
    assert finding.details["first_inversion_index"] == "1"
    assert finding.details["inversion_count"] == "2"
    assert finding.details["comparable_entry_count"] == "4"
    assert len(finding.details["highlight_bboxes"].split(" | ")) == 3
    assert "speaker" not in finding.model_dump_json()
    assert "2012" not in finding.model_dump_json()


@pytest.mark.parametrize("years, expected", [
    ((2018, 2020), False),
    ((2018, 2019, 2020), False),
    ((2018, 2020, 2020), True),
    ((2023, 2023, 2021), False),
])
def test_preserve_minimum_and_inversion_tolerance(
    tmp_path: Path, years: tuple[int, ...], expected: bool,
) -> None:
    findings = check_pdf_biosketch_publication_ordering(_document(tmp_path, years))
    assert bool(findings) == expected


@pytest.mark.parametrize("variant", [
    "no_parent", "gap", "different_section", "regular", "ambiguous", "columns",
    "url", "compact", "prose",
])
def test_no_sequence_from_uncertain_boundaries(tmp_path: Path, variant: str) -> None:
    doc = _document(tmp_path, (2016, 2019, 2022), variant=variant)
    assert not check_pdf_biosketch_publication_ordering(doc)


def test_a_missing_physical_page_breaks_the_section(tmp_path: Path) -> None:
    doc = _document(tmp_path, (2017, 2020, 2022))
    doc.pages[1].original_page_number = 3
    assert not check_pdf_biosketch_publication_ordering(doc)


def test_entries_before_the_presentations_heading_are_not_compared(tmp_path: Path) -> None:
    doc = _document(tmp_path, (2022, 2020, 2017))
    assert not check_pdf_biosketch_publication_ordering(doc)
