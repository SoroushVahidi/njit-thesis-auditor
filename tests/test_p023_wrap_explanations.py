"""P023 uses opposite spacing directions for wraps and ordinary prose."""

from __future__ import annotations

import pytest

from njit_auditor.finding_explanations import build_detailed_explanation, build_group_explanation
from njit_auditor.models import AuditFinding, Severity
from njit_auditor.report_outputs import audit_findings_to_json_dict
from njit_auditor.report_view import build_report_view

_BULLET = "bullet_item_not_single_spaced"


def test_bullet_wrap_explanation_agrees_with_highlight_and_fix() -> None:
    finding = AuditFinding(
        rule_id="P023", severity=Severity.WARNING, page=1,
        message="The lines within this bullet item appear double-spaced.",
        details={
            "issue_type": _BULLET,
            "bbox": "126.0,210.0,540.0,246.0",
            "line_pitch_pt": "24.00",
            "font_size_pt": "12.00",
            "suggested_fix": "Single-space the lines within this bullet item.",
        },
    )
    report = audit_findings_to_json_dict([finding], {"audit_type": "pdf"})
    card, = build_report_view(report, pdf_page_sizes=[(612, 792)]).findings
    assert card.has_highlight and card.issue_type == _BULLET
    assert "Single-space" in card.suggested_fix
    assert "Single-space" in card.detailed_explanation
    assert "does not appear to be double-spaced" not in card.detailed_explanation
    assert "between" in card.detailed_explanation


def test_grouped_bullets_do_not_inherit_the_prose_warning() -> None:
    text = build_group_explanation(rule_id="P023", issue_type=_BULLET)
    assert "Single-space" in text and "bullet" in text
    assert "between" in text and "Apply double spacing" not in text


@pytest.mark.parametrize("issue", [
    "possible_body_text_not_double_spaced", "numbered_item_not_single_spaced",
    "multiline_body_heading_not_single_spaced",
])
def test_only_bullet_items_get_the_bullet_instruction(issue: str) -> None:
    text = build_detailed_explanation(
        rule_id="P023", issue_type=issue, details={}, page=7, has_highlight=True,
    )
    assert "within this bullet" not in text
    if issue == "possible_body_text_not_double_spaced":
        assert "does not appear to be double-spaced" in text
    else:
        assert "Single-space" in text


def test_grouped_heading_advice_keeps_body_spacing_separate() -> None:
    text = build_group_explanation(
        rule_id="P023", issue_type="multiline_body_heading_not_single_spaced",
    )
    assert "Single-space" in text and "heading" in text
    assert "between" in text and "Apply double spacing" not in text
