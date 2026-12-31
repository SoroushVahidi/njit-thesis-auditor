"""Approval-page abbreviation advice is tied to printed affiliations only."""

import pymupdf as fitz
import pytest

from njit_auditor.highlight_targeting import parse_highlight_bboxes_from_details
from njit_auditor.pdf_layout import load_pdf_layout
from njit_auditor.polished_comments import build_polished_comment
from njit_auditor.report_outputs import audit_findings_to_json_dict
from njit_auditor.rules.pdf_approval_page_committee_blocks import (
    check_pdf_approval_page_committee_blocks,
)

_FULL = "New Jersey Institute of Technology"
_REVIEW = "approval_page_njit_abbreviation_review"


def _approval(*lines: str) -> bytes:
    with fitz.open() as doc:
        page = doc.new_page()
        for index, line in enumerate(("APPROVAL PAGE", _FULL, *lines)):
            page.insert_text((107, 90 + 22 * index), line, fontsize=11)
        return doc.tobytes()


def test_full_institution_in_committee_blocks_has_one_review_with_exact_targets() -> None:
    raw = _approval(
        "Placeholder A, Dissertation Advisor", "Date",
        f"Professor of Testing, {_FULL}",
        "Placeholder B, Committee Member", f"Affiliation: {_FULL}",
        "Placeholder C, Committee Member", f"Associate Professor, Test Lab, {_FULL}",
        "External Committee Member", "Assistant Professor, Example University",
    )
    findings = check_pdf_approval_page_committee_blocks(load_pdf_layout(raw))
    report = audit_findings_to_json_dict(findings, {"audit_type": "pdf"})
    assert {f["details"]["issue_type"] for f in report["findings"]} == {
        _REVIEW, "approval_page_university_location_review",
    }
    review, = [f for f in report["findings"] if f["details"]["issue_type"] == _REVIEW]
    assert review["rule_id"] == "P068" and review["student_visible_problem"]
    assert "Placeholder" not in str(review)
    details = review["details"]
    assert details["triage_tier"] == "review"
    assert "NJIT" in details["suggested_fix"]
    comment = build_polished_comment(rule_id="P068", page=1, details=details)
    assert "NJIT" in comment and "committee affiliations" in comment
    boxes = parse_highlight_bboxes_from_details(details)
    with fitz.open(stream=raw, filetype="pdf") as doc:
        # The first occurrence belongs to the masthead.
        targets = doc[0].search_for(_FULL)[1:]
        assert len(boxes) == len(targets) == 3
        for box, target in zip(boxes, targets, strict=True):
            assert box == pytest.approx(tuple(target), abs=0.1)


@pytest.mark.parametrize("line", [
    "Professor, NJIT",
    f"Professor, {_FULL} (NJIT)",
    f"Professor, {_FULL} Research Center",
    f"Visiting scholar at {_FULL}",
    f"Thanks to the professor, {_FULL}",
    f"Location: {_FULL}",
    "Affiliation: New Jersey Institute of Engineering",
    "Professor, Example University, Example City, NJ",
])
def test_abbreviation_review_ignores_unrelated_or_already_abbreviated_text(line: str) -> None:
    raw = _approval("Dissertation Advisor", "Professor, NJIT", "Committee Member", line)
    findings = check_pdf_approval_page_committee_blocks(load_pdf_layout(raw))
    assert not [f for f in findings if f.details["issue_type"] == _REVIEW]


def test_separate_whitespace_runs_restore_roles_without_mutating_layout() -> None:
    raw = _approval(
        "Dissertation Advisor", f"Professor, {_FULL}",
        "Committee Member", "Professor, NJIT",
        "External Committee Member", f"Professor, {_FULL}",
    )
    layout = load_pdf_layout(raw)
    for block in layout.pages[0].text_blocks:
        for line in block.lines:
            line.text_with_separators = line.text
            line.text = line.text.replace(" ", "")
    original = layout.model_dump()
    finding, = check_pdf_approval_page_committee_blocks(layout)
    assert finding.details["issue_type"] == _REVIEW
    assert len(parse_highlight_bboxes_from_details(finding.details)) == 1
    assert layout.model_dump() == original
