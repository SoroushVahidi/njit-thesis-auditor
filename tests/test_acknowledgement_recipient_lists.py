"""P043 distinguishes explicit mixed recipients from references to other people."""

import pymupdf as fitz
import pytest

from njit_auditor.issue_type_explanations import explain_issue_type
from njit_auditor.pdf_layout import load_pdf_layout
from njit_auditor.polished_comments import build_polished_comment
from njit_auditor.report_outputs import audit_findings_to_json_dict
from njit_auditor.rules.pdf_acknowledgements_indentation import (
    check_pdf_acknowledgements_organization,
)

_ADVISOR = "I thank my advisor for careful comments on the study."
_PERSONAL = "I thank my parents for their encouragement."
_REVIEW = "acknowledgements_group_order_review"


def _report(*paragraphs: str) -> list[dict]:
    with fitz.open() as doc:
        page = doc.new_page()
        page.insert_text((215, 84), "ACKNOWLEDGMENTS", fontsize=14)
        for i, text in enumerate(paragraphs):
            page.insert_text((144 if i else 108, 140 + 28 * i), text, fontsize=10)
        findings = check_pdf_acknowledgements_organization(load_pdf_layout(doc.tobytes()))
        return audit_findings_to_json_dict(findings, {"audit_type": "pdf"})["findings"]


@pytest.mark.parametrize("text", [
    "I thank my committee, mentors, and friends for many hours of discussion.",
    "I am grateful to the committee members and my family for their encouragement.",
    "I appreciate my committee and our parents.",
    "I thank my committee members and my friends and family.",
])
def test_mixed_personal_recipients_get_one_localized_advisory(text: str) -> None:
    item, = _report(_ADVISOR, text, _PERSONAL)
    assert item["rule_id"] == "P043" and item["page"] == 1
    assert item["student_visible_problem"] and item["student_facing_role"] == "advisory"
    details = item["details"]
    assert details["issue_type"] == _REVIEW and details["triage_tier"] == "review"
    _, top, _, bottom = map(float, details["bbox"].split(","))
    assert top < 168 < bottom < 180
    assert "personal" in details["suggested_fix"] and "last" in details["suggested_fix"]
    assert "personal" in explain_issue_type("P043", _REVIEW, details)
    assert "personal" in build_polished_comment(rule_id="P043", page=1, details=details)
    assert text not in str(item)


def test_group_explanation_covers_both_reviews_without_assuming_a_specific_pair() -> None:
    explanation = explain_issue_type("P043", _REVIEW)
    assert "personal thanks" in explanation and "separate advisor" in explanation
    assert "advisor and committee appear together" not in explanation


@pytest.mark.parametrize("text", [
    "I thank my committee for meeting my parents and friends.",
    "I thank my committee, who also helped my family and friends.",
    "I thank my committee members as teachers and friends.",
    "I thank my committee and friends of the institute for their advice.",
    "I thank my committee and my family's representative for their time.",
    "I thank my committee for their time. My parents and friends attended.",
    "My committee and my friends attended a conference.",
    "I thank the laboratory staff and friends for their support.",
    "I thank my committee for reviewing the manuscript.",
])
def test_no_personal_review_for_context_or_separate_groups(text: str) -> None:
    assert _report(_ADVISOR, text, _PERSONAL) == []


def test_order_warning_and_joint_opening_retain_their_own_advice() -> None:
    mixed = "I thank my committee members and friends for their time."
    violation, = _report(_PERSONAL, _ADVISOR, mixed)
    assert violation["details"]["issue_type"] == "acknowledgements_group_order"
    joint, = _report("I thank my advisor and my committee for their guidance.", _PERSONAL)
    assert joint["details"]["issue_type"] == _REVIEW
    assert "separate advisor and committee paragraphs" in joint["details"]["suggested_fix"]


def test_mixed_first_paragraph_and_later_context_boundary() -> None:
    mixed = "I thank my advisor and my family for their kind support."
    item, = _report(mixed, _PERSONAL)
    assert item["details"]["issue_type"] == _REVIEW
    assert "personal" in item["details"]["suggested_fix"]
    assert _report(_ADVISOR, "I appreciate the laboratory staff.", mixed) == []
