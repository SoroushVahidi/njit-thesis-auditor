"""Keep detailed report guidance specific to each reviewed formatting issue."""

import pytest

from njit_auditor.finding_explanations import build_detailed_explanation, build_group_explanation


@pytest.mark.parametrize(("rule", "issue", "terms"), [
    ("P043", "acknowledgements_group_order_review",
     ("advisor", "committee", "personal thanks")),
    ("P055", "lot_repeated_table_label", ("Table", "column heading", "numbers", "captions")),
    ("P055", "lof_repeated_figure_label", ("Figure", "column heading", "numbers", "captions")),
    ("P064", "references_justification_differs_from_body",
     ("right", "justified", "hanging indents", "final lines")),
    ("P068", "approval_page_njit_abbreviation_review",
     ("committee affiliations", "NJIT", "only if", "approved")),
])
def test_individual_and_group_details_explain_the_same_review(
    rule: str, issue: str, terms: tuple[str, ...],
) -> None:
    group = build_group_explanation(rule_id=rule, issue_type=issue)
    detail = build_detailed_explanation(
        rule_id=rule, issue_type=issue, page=3, has_highlight=True,
        details={"line_preview": "private sample"},
    )
    assert all(term in group for term in terms)
    assert "private sample" not in detail
    assert group in detail and "page 3" in detail


@pytest.mark.parametrize("value", ["true", "false", "unknown", ""])
def test_only_explicit_personal_recipients_trigger_mixed_opening_advice(value: str) -> None:
    text = build_detailed_explanation(
        rule_id="P043", issue_type="acknowledgements_group_order_review",
        details={"personal_recipients": value}, page=4, has_highlight=True,
    )
    assert "personal thanks" in text
    assert ("academic" in text) == (value == "true")
    if value != "true":
        assert text.index("advisor") < text.index("committee") < text.index("personal thanks")


@pytest.mark.parametrize(("rule", "issue", "excluded"), [
    ("P043", "acknowledgements_first_paragraph_indented", "personal thanks"),
    ("P055", "body_figure_reference_abbreviated", "column heading"),
    ("P064", "references_publication_date_repeated", "hanging indents"),
    ("P068", "approval_page_university_location_review", "abbreviation"),
])
def test_other_issues_keep_their_own_guidance(rule: str, issue: str, excluded: str) -> None:
    text = build_detailed_explanation(
        rule_id=rule, issue_type=issue, details={"personal_recipients": "true"},
        page=None,
    )
    assert excluded not in text
