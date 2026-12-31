"""Single-word title evidence remains actionable without a full title diagnostic."""

import pytest

from njit_auditor.report_outputs import individual_finding_comment_and_fix
from njit_auditor.report_view import build_report_view
from njit_auditor.title_case_student_preview import title_case_comment_and_fix


@pytest.mark.parametrize(("rule", "issue", "context"), [
    ("P017", "possible_title_case_issue", {"caption_type": "table"}),
    ("P020", "possible_title_capitalization_issue", {"source": "heading"}),
    ("P024", "toc_level_capitalization", {"entry_level": "2"}),
    ("P024", "list_of_tables_title_case", {}),
])
def test_single_word_advice_matches_in_card_details_and_exports(
    rule: str, issue: str, context: dict[str, str],
) -> None:
    details = {
        **context, "issue_type": issue, "expected_or_reason": "minor_word_requires_lowercase",
        "flagged_word": "Across", "corrected_word": "across", "line_preview": "Flow Across ABC",
    }
    if rule == "P020":
        details["corrected_title_preview"] = "Flow across ABC"
    view = build_report_view({
        "metadata": {"audit_type": "pdf"},
        "findings": [{
            "rule_id": rule, "severity": "WARNING", "message": "Check title.",
            "page": 2, "details": details,
        }],
    })
    card, = view.findings
    note, fix = individual_finding_comment_and_fix(
        rule, issue, severity="WARNING", page=2, details=details,
    )
    for text in (card.polished_comment, card.detailed_explanation, note):
        assert "preposition" in text and "lowercase" in text
        assert "capitalize the specific word" not in text
        assert "capitalized as" not in text
    for text in (card.suggested_fix, fix):
        assert "Across" in text and "across" in text
        if rule == "P020":
            assert "Flow across ABC" in text
        else:
            assert "Flow" not in text


def test_phrase_component_requires_an_attested_preposition() -> None:
    details = {
        "issue_type": "list_of_tables_title_case", "flagged_word": "Means",
        "corrected_word": "means", "expected_or_reason": "minor_word_requires_lowercase",
        "line_preview": "Sample Means and Medians",
    }
    assert title_case_comment_and_fix(details) is None
    details["line_preview"] = "Sample Means Estimated by means of Filters"
    assert title_case_comment_and_fix(details) is None
    details["line_preview"] = "Sorting by Means of Filters"
    result = title_case_comment_and_fix(details)
    assert result is not None
    assert "part of a preposition" in result[0]
    assert "Means" in result[1] and "means" in result[1]
    assert "Sorting" not in str(result)


@pytest.mark.parametrize(("word", "kind"), [
    ("The", "article"), ("And", "conjunction"), ("For", "conjunction or preposition"),
])
def test_stored_connector_category(word: str, kind: str) -> None:
    pair = title_case_comment_and_fix({
        "issue_type": "list_of_tables_title_case",
        "expected_or_reason": "minor_word_requires_lowercase",
        "flagged_word": word, "corrected_word": word.lower(),
    })
    assert pair is not None and kind in pair[0]
    assert word in pair[1] and word.lower() in pair[1]


@pytest.mark.parametrize("override", [
    {"issue_type": "list_of_figures_title_case"},
    {"issue_type": "toc_level_capitalization", "entry_level": "3"},
    {"issue_type": "possible_title_case_issue", "caption_type": "figure"},
    {"issue_type": "possible_title_capitalization_issue", "source": "body"},
    {"expected_or_reason": "major_word_requires_capital"},
    {"flagged_word": "IN"},
    {"corrected_word": "at"},
    {"flagged_word": "Private", "corrected_word": "private"},
    {"flagged_word": "Two Words", "corrected_word": "two words"},
    {"corrected_word": ""},
])
def test_incomplete_or_unrelated_evidence_does_not_invent_a_rewrite(
    override: dict[str, str],
) -> None:
    details = {
        "issue_type": "list_of_tables_title_case", "flagged_word": "In",
        "corrected_word": "in", "expected_or_reason": "minor_word_requires_lowercase",
        **override,
    }
    assert title_case_comment_and_fix(details) is None
