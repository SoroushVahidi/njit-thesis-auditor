"""A complete access note and an independently repeated year occupy distinct fields."""

import pymupdf as fitz
import pytest

from njit_auditor.finding_explanations import build_detailed_explanation
from njit_auditor.issue_type_explanations import explain_issue_type
from njit_auditor.pdf_layout import load_pdf_layout
from njit_auditor.report_outputs import audit_findings_to_json_dict
from njit_auditor.report_view import build_report_view, report_view_to_dict
from njit_auditor.rules.pdf_citation_dates import repeated_publication_date
from njit_auditor.rules.pdf_references_citations_structural import (
    check_pdf_references_citations_structural,
)
from njit_auditor.student_pdf_report import render_student_report_text

_CITATION = "A. Example. 2020. A resource for comparing sample collections."
_SOURCE = "https://example.org/data-set."


@pytest.mark.parametrize("note", ["Accessed 2024-02-29.", "Retrieved 2021-05-11."])
def test_access_note_followed_by_independent_publication_year(note: str) -> None:
    match = repeated_publication_date([_CITATION, note, "(2020).", _SOURCE])
    assert match is not None
    assert match.fragments == ((2, "(2020)"),)
    assert "Keep 2020 after the authors" in match.correction()
    assert "Keep the access date" in match.correction()


@pytest.mark.parametrize("note", [
    "Accessed 2024-02-29.",
    "Accessed 2020-06-15.",
    "Accessed (2020).",
    "Accessed 2024-02-29. (2024).",
    "Accessed 2024-02-29. (2019).",
    "Accessed 2020-06-15. (2020).",
    "Accessed 2019-06-15. (2020).",
    "Accessed 2023-02-29. (2020).",
    "Accessed 2024-02-29 (2020).",
    "Accessed 2024-02-29. (2020). Online first.",
    "Published online 2024-02-29. (2020).",
    "Revised 2024-02-29. (2020).",
    "Accessed 2024-02-29. (2020). Technical report.",
    "Workshop in Sample City. Accessed 2024-02-29. (2020).",
])
def test_access_or_event_year_is_not_a_duplicate(note: str) -> None:
    assert repeated_publication_date([_CITATION, note, _SOURCE]) is None


def test_trailing_year_requires_author_year_and_url() -> None:
    note = "Accessed 2024-01-01. (2020)."
    assert repeated_publication_date([_CITATION, note]) is None
    assert repeated_publication_date([_CITATION.replace(" 2020.", ""), note, _SOURCE]) is None
    assert repeated_publication_date([_CITATION, note, "Printed edition."]) is None


def test_only_the_trailing_year_gets_a_web_highlight() -> None:
    with fitz.open() as doc:
        doc.new_page().insert_text((108, 90), "CHAPTER 1 INTRODUCTION")
        refs = doc.new_page()
        refs.insert_text((253, 85), "REFERENCES", fontsize=14)
        refs.insert_text((108, 125), f"[101] {_CITATION}")
        refs.insert_text((144, 142), "Accessed 2024-01-01. (2020). https://example.org/data-")
        refs.insert_text((144, 159), "set.")
        refs.insert_text((108, 185), f"[102] {_CITATION}")
        refs.insert_text((144, 202), f"Accessed 2024-01-01. {_SOURCE}")
        layout = load_pdf_layout(doc.tobytes())
        finding, = [
            f for f in check_pdf_references_citations_structural(layout)
            if f.details["issue_type"] == "references_publication_date_repeated"
        ]
        report = audit_findings_to_json_dict([finding], {"audit_type": "pdf"})
        row, = report["findings"]
        assert row["student_visible_problem"] and row["page"] == 2
        details = row["details"]
        target, = refs.search_for("(2020)")
        box = fitz.Rect(*map(float, details["highlight_bboxes"].split(",")))
        assert tuple(box) == pytest.approx(tuple(target), abs=0.1)
        assert not any(box.intersects(r) for r in refs.search_for("Accessed 2024-01-01"))
        assert details["suggested_fix"] == finding.details["suggested_fix"]
        assert "reference 101," in details["suggested_fix"]
        assert "Keep the access date." in details["suggested_fix"]
        card, = report_view_to_dict(build_report_view(report))["findings"]
        for field in ("issue_type_explanation", "detailed_explanation"):
            assert "venue" not in card[field].lower()
            assert "parentheses" in card[field]
            assert "access date" in card[field]
        text = render_student_report_text([card], file_name="synthetic.pdf")
        assert card["detailed_explanation"] in text
        assert details["suggested_fix"] in text


@pytest.mark.parametrize(("rule", "issue"), [
    ("P045", "biosketch_publication_date_repeated"),
    ("P064", "references_publication_date_repeated"),
])
def test_date_explanations_cover_full_dates_without_assuming_a_venue(
    rule: str, issue: str,
) -> None:
    details = {"line_preview": "private sample", "entry_index": "0"}
    explanation = explain_issue_type(rule, issue, details)
    detail = build_detailed_explanation(
        rule_id=rule, issue_type=issue, details=details, page=None,
    )
    for wording in (explanation, detail):
        assert "parentheses" in wording and "access date" in wording
        assert "venue" not in wording and "private sample" not in wording
    assert "month" in detail and "day" in detail


def test_reference_alignment_does_not_receive_duplicate_date_advice() -> None:
    issue = "references_justification_differs_from_body"
    assert "access date" not in explain_issue_type("P064", issue)
    assert "access date" not in build_detailed_explanation(
        rule_id="P064", issue_type=issue, details={}, page=2, has_highlight=True,
    )
