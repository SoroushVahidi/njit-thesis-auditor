"""Subtitle word targeting in a single bold title run with a separate number."""

import pymupdf as fitz
import pytest

from njit_auditor.pdf_layout import load_pdf_layout
from njit_auditor.pdf_models import PdfDocument
from njit_auditor.report_outputs import audit_findings_to_json_dict
from njit_auditor.rules.pdf_heading_levels import check_pdf_heading_level_styles

_ISSUE = "level3_subtitle_initial_lowercase"


def _document(
    title: str = "Field methods: testing the samples", *, number: str = "1.2.3",
    font: str = "tibo", duplicate: bool = False, listed: str = "", folio: str = "2",
    section: str = "TABLE OF CONTENTS",
) -> PdfDocument:
    with fitz.open() as source:
        toc = source.new_page()
        toc.insert_text((205, 85), section)
        toc.insert_text((108, 165), f"{number} {listed or title} .......... {folio}")
        chapter = source.new_page()
        chapter.insert_text((210, 85), "CHAPTER 1 INTRODUCTION")
        page = source.new_page()
        page.insert_text((96, 150), number, fontname="tibo", fontsize=12)
        page.insert_text((156, 150), title, fontname=font, fontsize=12)
        if duplicate:
            page.insert_text((152, 150), "Another heading", fontname="tibo", fontsize=12)
        page.insert_text((96, 190), "Background: testing the samples in paragraph text.")
        return load_pdf_layout(source.tobytes())


@pytest.mark.parametrize("title", [
    "Field methods: testing the samples",
    "Testing field observations: testing the samples",
    "Examples (Group B): wide and narrow letters",
])
def test_subtitle_has_an_exact_word_box_and_keeps_the_heading(title: str) -> None:
    doc = _document(title)
    page = doc.pages[-1]
    original = page.model_dump()
    (finding,) = check_pdf_heading_level_styles(doc)
    assert finding.details["issue_type"] == _ISSUE
    assert finding.rule_id == "P027" and finding.page == 3
    assert finding.details["source_q_rule_id"] == "Q051"
    assert "after the colon" in finding.details["suggested_fix"]
    assert finding.details["line_preview"] == ""
    raw = audit_findings_to_json_dict([finding], {"audit_type": "pdf"})
    assert raw["findings"][0]["student_visible_problem"]
    with fitz.open(stream=doc.pdf_source, filetype="pdf") as pdf:
        words = pdf[2].get_text("words")
        (target,) = [b for a, b in zip(words, words[1:]) if a[4].endswith(":") and a[1] < 150]
        assert target[4] == title.split(": ")[1].split()[0]
        box = tuple(map(float, finding.details["bbox"].split(",")))
        assert box == pytest.approx(target[:4], abs=0.051)
    assert page.model_dump() == original
    assert page.text_blocks[-1].lines[0].spans[0].char_x_bounds is None


@pytest.mark.parametrize("title", [
    "Field methods and observations",
    "Field methods: testing",
    "Field methods:testing the samples",
    "Field methods: testing: sample units",
    "Field methods: Testing the samples",
    "Field methods: NASA sample groups",
    "Field methods: pH sample groups",
    "Field methods: x model results",
    "Field methods: x-axis sensor calibration",
    "Field methods: a comparison of methods",
    "Field methods: 2 samples per group",
    "Field methods (x + y): testing the samples",
    "Field methods (Group B): Testing the samples",
])
def test_no_subtitle_change_for_correct_or_ambiguous_entries(title: str) -> None:
    fs = check_pdf_heading_level_styles(_document(title))
    assert not any(f.details.get("issue_type") == _ISSUE for f in fs)


@pytest.mark.parametrize("options", [
    {"number": "1.2"}, {"number": "1.2.3.4"}, {"font": "tiro"}, {"duplicate": True},
    {"listed": "Field methods: testing the samples separately"}, {"folio": "3"},
    {"section": "LIST OF FIGURES"},
])
def test_subtitle_needs_a_unique_bold_title_with_matching_contents(options: dict) -> None:
    fs = check_pdf_heading_level_styles(_document(**options))
    assert not any(f.details.get("issue_type") == _ISSUE for f in fs)


def test_unmeasured_text_is_never_split_by_estimated_word_width() -> None:
    doc = _document()
    for block in doc.pages[-1].text_blocks:
        for line in block.lines:
            for span in line.spans:
                span.char_x_bounds = None
    assert not check_pdf_heading_level_styles(doc)
