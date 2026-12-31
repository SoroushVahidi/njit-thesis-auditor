"""Keep specific committee and publication guidance in student-facing reports."""

import html
from pathlib import Path

import pymupdf as fitz
import pytest
from fastapi.testclient import TestClient
from test_web_app import _inject_complete_job_with_findings

from njit_auditor import web_app
from njit_auditor.highlight_targeting import parse_highlight_bboxes_from_details
from njit_auditor.pdf_layout import load_pdf_layout
from njit_auditor.rules.pdf_approval_page_committee_blocks import (
    check_pdf_approval_page_committee_blocks,
)
from njit_auditor.rules.pdf_references_citations_structural import (
    check_pdf_references_citations_structural,
)


def _sample() -> bytes:
    with fitz.open() as doc:
        approval = doc.new_page()
        for i, text in enumerate([
            "APPROVAL PAGE",
            "Dissertation Advisor", "Professor, New Jersey Institute of Technology",
            "Committee Member", "Professor, New Jersey Institute of Technology",
            "Committee Member", "Professor, NJIT",
            "External Committee Member", "Professor, Example University",
        ]):
            approval.insert_text((108, 90 + i * 27), text)
        body = doc.new_page()
        body.insert_text((108, 84), "CHAPTER 1 INTRODUCTION")
        refs = doc.new_page()
        refs.insert_text((240, 84), "REFERENCES", fontsize=14)
        for i, (x, text) in enumerate([
            (108, "[123] A. Sample. 2020. A Test of Controls."),
            (144, "In Proceedings of the Test Conference."),
            (144, "Example Press, Test City, (September 2020), 13-34."),
            (108, "[124] J. Example. 2022. A Study of Tests."),
            (144, "Transactions on Synthetic Examples (July 2022). https://example.org/ab"),
        ]):
            refs.insert_text((x, 150 + i * 18), text)
        return doc.tobytes()


def test_committee_and_date_advice_survives_web_export(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    raw = _sample()
    layout = load_pdf_layout(raw)
    findings = check_pdf_approval_page_committee_blocks(layout)
    findings.extend(check_pdf_references_citations_structural(layout))
    assert [f.rule_id for f in findings] == ["P068", "P068", "P064", "P064"]
    runtime = tmp_path / "runtime"
    monkeypatch.setenv("NJIT_AUDITOR_WEB_RUNTIME_DIR", str(runtime))
    monkeypatch.setattr(web_app, "RUNTIME_DIR", runtime)
    monkeypatch.setattr(web_app, "_jobs", {})
    job = _inject_complete_job_with_findings(
        web_app, tmp_path, findings=findings, file_name="synthetic.pdf",
        audit_type="pdf", page_count=3,
    )
    (runtime / job / "upload.pdf").write_bytes(raw)
    client = TestClient(web_app.app)
    response = client.get(f"/audits/{job}")
    assert response.status_code == 200
    cards = " ".join(html.unescape(response.text).split())
    report = client.get(f"/audits/{job}/download/comments.pdf")
    assert report.status_code == 200
    with fitz.open(stream=report.content, filetype="pdf") as doc:
        comments = " ".join(" ".join(p.get_text().split()) for p in doc)
    for i, finding in enumerate(findings):
        advice = finding.details["suggested_fix"]
        assert advice in cards
        assert advice in comments
        result = client.get(
            f"/audits/{job}/highlighted-page.pdf",
            params={"page": finding.page, "finding_id": f"f{i}",
                    "rule_id": finding.rule_id, "issue_type": finding.details["issue_type"]},
        )
        assert result.status_code == 200
        with fitz.open(stream=result.content, filetype="pdf") as page:
            assert len(page) == 1
            marks = [a.rect for a in page[0].annots() or []]
            boxes = parse_highlight_bboxes_from_details(finding.details)
            assert len(marks) == len(boxes) > 0
            for box in map(fitz.Rect, boxes):
                assert any((box.tl + box.br) / 2 in mark for mark in marks)
