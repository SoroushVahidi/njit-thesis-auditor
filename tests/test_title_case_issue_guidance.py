"""Title-case help must support both directions of a word-level correction."""

import html
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from test_web_app import _inject_complete_job_with_findings

from njit_auditor import web_app
from njit_auditor.issue_type_explanations import explain_issue_type
from njit_auditor.models import AuditFinding, Severity
from njit_auditor.rules.pdf_title_capitalization import (
    check_njit_title_case_phrase,
    title_case_diagnostic_details,
)


@pytest.mark.parametrize(("rule", "issue", "subject"), [
    ("P020", "possible_title_capitalization_issue", "Level 2 heading"),
    ("P024", "list_of_tables_title_case", "List of Tables entry"),
])
@pytest.mark.parametrize(("title", "corrected"), [
    ("Flow With ABC Sensors", "Flow with ABC Sensors"),
    ("Tools for dry Air", "Tools for Dry Air"),
    ("Logs In small Bins", "Logs in Small Bins"),
    ("Maps of Wetlands: in a Park", "Maps of Wetlands: In a Park"),
])
def test_title_help_agrees_with_word_changes_on_page_and_issue_group(
    rule: str, issue: str, subject: str, title: str, corrected: str,
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    issues = check_njit_title_case_phrase(title)
    assert issues and not check_njit_title_case_phrase(corrected)
    details = title_case_diagnostic_details(title, issues, subject=subject, title_bbox=None)
    assert details["title_case_corrected"] == corrected
    details.update(
        issue_type=issue, expected_or_reason=issues[0]["reason"], bbox="100,100,300,115",
        flagged_word=issues[0]["word"], corrected_word=issues[0]["expected"],
    )
    finding = AuditFinding(
        rule_id=rule, page=1, severity=Severity.WARNING, message="Review title.", details=details,
    )
    runtime = tmp_path / "runtime"
    monkeypatch.setenv("NJIT_AUDITOR_WEB_RUNTIME_DIR", str(runtime))
    monkeypatch.setattr(web_app, "RUNTIME_DIR", runtime)
    monkeypatch.setattr(web_app, "_jobs", {})
    job = _inject_complete_job_with_findings(
        web_app, tmp_path, findings=[finding], file_name="synthetic.pdf",
        audit_type="pdf", page_count=1,
    )
    client = TestClient(web_app.app)
    group = f"rule/{rule}/issue-type/{issue.replace('_', '-')}"
    for route in ("page/1", group):
        response = client.get(f"/audits/{job}/problems/{route}")
        assert response.status_code == 200
        body = " ".join(html.unescape(response.text).split())
        help_text = explain_issue_type(rule, issue)
        assert help_text in body and corrected in body
        assert "Capitalize the flagged word" not in body
        assert "terminal punctuation" not in help_text
        assert "4+" not in help_text
        assert title not in help_text
        for term in ("major words", "prepositions", "lowercase", "subtitle", "acronyms"):
            assert term in help_text


def test_table_period_and_figure_sentence_case_keep_separate_advice() -> None:
    period = explain_issue_type("P053", "lot_entry_has_terminal_period")
    figure = explain_issue_type("P024", "list_of_figures_title_case")
    assert "final period" in period and "prepositions" not in period
    assert "sentence case" in figure and "prepositions" not in figure
