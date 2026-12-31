"""Approval-page location reviews use only the printed affiliation block."""

import json

import pymupdf
import pytest

from njit_auditor.models import AuditFinding
from njit_auditor.pdf_layout import load_pdf_layout
from njit_auditor.report_outputs import audit_findings_to_json_dict
from njit_auditor.report_view import build_report_view
from njit_auditor.rules.pdf_approval_page_committee_blocks import (
    check_pdf_approval_page_committee_blocks,
)
from njit_auditor.web_app import _highlight_boxes_by_page

_CITY = "approval_page_affiliation_city_review"
_TARGET = "Assistant Professor of Design, Example Research Institute, MA"


def _check(
    affiliation: str = _TARGET, *, continuation: str = "",
    member: str = "Committee Member", heading: str = "APPROVAL PAGE",
    separated: bool = False,
) -> list[AuditFinding]:
    with pymupdf.open() as doc:
        page = doc.new_page(width=612, height=792)
        for y, text in [
            (85, heading), (135, "Dissertation Advisor"), (150, "Professor, NJIT"),
            (210, member), (225, affiliation), (240, continuation),
        ]:
            if text:
                page.insert_text((108, y), text, fontsize=11)
        layout = load_pdf_layout(doc.tobytes())
    if separated:
        for block in layout.pages[0].text_blocks:
            for line in block.lines:
                if line.text == heading:
                    continue
                line.text_with_separators = line.text
                line.text = line.text.replace(" ", "")
    return check_pdf_approval_page_committee_blocks(layout)


@pytest.mark.parametrize("separated", [True, False])
def test_terminal_state_review_targets_affiliation_and_keeps_text_private(separated: bool) -> None:
    (review,) = _check(separated=separated)
    assert review.details["issue_type"] == _CITY and review.details["triage_tier"] == "review"
    report = audit_findings_to_json_dict([review], {"audit_type": "pdf"})
    (card,) = build_report_view(report).findings
    assert card.has_highlight and card.page == 1
    assert "city" in card.polished_comment.lower()
    assert "city and state" in card.suggested_fix and "next line" in card.suggested_fix
    assert "Example Research" not in json.dumps(report)
    (box,) = _highlight_boxes_by_page(report["findings"])[1]
    assert 210 < box[1] < 225 < box[3] < 240


@pytest.mark.parametrize("institution", ["Example University, NJ", "Example College, NY"])
def test_location_is_a_review_even_when_the_role_omits_external(institution: str) -> None:
    (review,) = _check("Professor, " + institution)
    assert review.details["issue_type"] == _CITY


@pytest.mark.parametrize("line", [
    "Professor, Example University, Sample City, NJ",
    "Professor, Example College, Sample City, MA",
    "Professor, Example Institute, ZZ",
    "Professor, Example University, PhD",
    "Professor, NJIT, NJ",
    "Professor, New Jersey Institute of Technology, NJ",
    "Professor, Example Laboratory, MI",
    "Research Fellow, Example University, IL",
])
def test_present_locations_and_ambiguous_fields_do_not_prompt(line: str) -> None:
    assert not any(f.details["issue_type"] == _CITY for f in _check(line))


def test_require_heading_member_and_single_affiliation_row() -> None:
    for result in (
        _check(continuation="Sample City, MA"),
        _check(member="Dissertation Advisor"),
        _check(member="Signature"),
        _check(heading="ABSTRACT"),
    ):
        assert not any(f.details["issue_type"] == _CITY for f in result)


def test_university_without_any_location_retains_existing_review() -> None:
    (review,) = _check("Professor, Example University")
    assert review.details["issue_type"] == "approval_page_university_location_review"


def test_dedicated_state_span_and_existing_university_review_stay_separate() -> None:
    with pymupdf.open() as doc:
        page = doc.new_page(width=612, height=792)
        for y, text in [
            (85, "APPROVAL PAGE"), (135, "Dissertation Advisor"), (150, "Professor, NJIT"),
            (210, "Committee Member"), (225, "Professor, Example University"),
            (285, "Committee Member"), (300, "Professor, Example College, "),
        ]:
            page.insert_text((108, y), text, fontsize=11)
        state_x = 108 + pymupdf.get_text_length("Professor, Example College, ", fontsize=11)
        page.insert_text((state_x, 300), "NJ", fontname="hebo", fontsize=11)
        layout = load_pdf_layout(doc.tobytes())
    findings = check_pdf_approval_page_committee_blocks(layout)
    assert len(findings) == 2
    older, city = findings
    assert older.details["issue_type"] == "approval_page_university_location_review"
    assert city.details["issue_type"] == _CITY
    assert float(city.details["bbox"].split(",")[0]) == pytest.approx(state_x, abs=0.1)
