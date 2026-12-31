"""Subtitle word targeting in a single bold title run with a separate number."""

import pymupdf as fitz
import pytest

from njit_auditor.high_volume_student_preview import p027_heading_location_label
from njit_auditor.pdf_layout import load_pdf_layout
from njit_auditor.pdf_models import PdfDocument
from njit_auditor.report_outputs import audit_findings_to_json_dict
from njit_auditor.report_view import build_report_view, report_view_to_dict
from njit_auditor.rules.pdf_heading_levels import check_pdf_heading_level_styles
from njit_auditor.student_cards import student_card_fields
from njit_auditor.student_pdf_report import render_student_report_text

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


def test_same_page_subtitle_locations_use_distinct_numbers_without_title_text() -> None:
    titles = {"1.2.9": "Field methods: testing the samples", "1.2.10": "Models: fitting the data"}
    with fitz.open() as source:
        toc = source.new_page()
        toc.insert_text((205, 85), "TABLE OF CONTENTS")
        for i, (number, title) in enumerate(titles.items()):
            toc.insert_text((108, 165 + 30 * i), f"{number} {title} .......... 2")
        source.new_page().insert_text((210, 85), "CHAPTER 1 INTRODUCTION")
        page = source.new_page()
        for i, (number, title) in enumerate(titles.items()):
            page.insert_text((96, 150 + 90 * i), number, fontname="tibo", fontsize=12)
            page.insert_text((156, 150 + 90 * i), title, fontname="tibo", fontsize=12)
        doc = load_pdf_layout(source.tobytes())

    findings = check_pdf_heading_level_styles(doc)
    data = audit_findings_to_json_dict(findings, {"audit_type": "pdf"})
    view = build_report_view(data, pdf_page_sizes=[(595, 842)] * 3)
    cards = report_view_to_dict(view)["findings"]
    text = render_student_report_text(cards, file_name="synthetic.pdf")
    for card, number in zip(cards, titles, strict=True):
        assert card["issue_type"] == _ISSUE and card["has_highlight"]
        short = f"Level 3 heading {number}"
        assert card["location_label"] == f"Page 3 — {short}"
        assert student_card_fields(card)["student_location"] == short
        assert f"Location: Page 3 — {short}\n" in text
        assert titles[number] not in text


@pytest.mark.parametrize("pattern", ["", "1.2", "1.2.3.4", "1.2.3 Title", "1.2.3\ntext"])
def test_unverified_subtitle_numbers_stay_out_of_location(pattern: str) -> None:
    details = {"issue_type": _ISSUE, "inferred_level": "3", "heading_pattern": pattern}
    assert p027_heading_location_label(details, page_prefix="Page 3") == "Page 3"


def test_subtitle_number_fallback_is_limited_to_level_three_without_preview() -> None:
    details = {"issue_type": _ISSUE, "inferred_level": "3", "heading_pattern": "A.2.3"}
    assert p027_heading_location_label(details, page_prefix="Page 3") == (
        "Page 3 — Level 3 heading A.2.3"
    )
    for change in ({"inferred_level": "2"}, {"issue_type": "other"}):
        assert p027_heading_location_label({**details, **change}, page_prefix="Page 3") == "Page 3"
    details["line_preview"] = "A.2.3 Methods"
    assert p027_heading_location_label(details, page_prefix="Page 3") == (
        'Page 3 — Level 3 heading "A.2.3 Methods"'
    )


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
