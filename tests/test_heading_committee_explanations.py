"""Detailed and grouped cards must describe the selected issue without quoting fields."""

from __future__ import annotations

import pytest

from njit_auditor.finding_explanations import build_detailed_explanation, build_group_explanation


@pytest.mark.parametrize(("rule", "issue", "expected", "unrelated"), [
    ("P027", "level1_title_not_centered", ("center", "chapter number"), "capitalization"),
    ("P086", "bold_heading_without_section_number", ("section number", "bold"), "level 4"),
    ("P068", "approval_page_affiliation_order_review", ("roster", "affiliation"), "rank"),
    ("P068", "approval_page_rank_order_review", ("roster", "rank"), "location"),
    ("P068", "approval_page_university_location_review", ("roster", "city"), "rank"),
])
def test_detail_and_group_keep_issue_specific_scope(
    rule: str, issue: str, expected: tuple[str, str], unrelated: str,
) -> None:
    details = {"line_preview": "Synthetic private preview", "issue_type": issue}
    detail = build_detailed_explanation(
        rule_id=rule, issue_type=issue, details=details, page=7, has_highlight=True,
    )
    group = build_group_explanation(rule_id=rule, issue_type=issue)
    assert group in detail and "page 7" in detail
    assert "page 7" not in group and "Synthetic" not in detail
    assert all(word in group.lower() for word in expected)
    assert unrelated not in group.lower()


def test_rank_review_stays_separate_from_signature_counts() -> None:
    text = build_detailed_explanation(
        rule_id="P068",
        issue_type="approval_page_signature_blocks_sparse",
        page=3,
        details={"role_label_count": "4", "signature_date_indicator_count": "2"},
        has_highlight=True,
    )
    assert "2 signature" in text and "4 committee" in text
    assert "rank" not in text.lower()


def test_capitalization_and_unknown_heading_issues_keep_their_own_guidance() -> None:
    case = build_group_explanation(rule_id="P027", issue_type="level1_not_all_caps")
    unknown = build_group_explanation(rule_id="P027", issue_type="unrecognized_heading_issue")
    assert "ALL CAPS" in case
    assert "capitalization" in unknown and "chapter number" not in unknown
