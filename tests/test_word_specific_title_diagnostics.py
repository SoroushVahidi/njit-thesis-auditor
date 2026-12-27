"""Word-level NJIT title-case reporting through the audit and download paths."""

from __future__ import annotations

import html
from pathlib import Path

import pymupdf as fitz
import pytest
from fastapi.testclient import TestClient
from pdf_link_helpers import extract_audit_pdf_links
from test_web_app import _inject_complete_job_with_findings

from njit_auditor.audit_runner import run_pdf_audit_full
from njit_auditor.highlight_targeting import parse_highlight_bboxes_from_details
from njit_auditor.models import AuditFinding, Severity
from njit_auditor.pdf_title_case_highlights import attach_title_case_word_highlights
from njit_auditor.report_outputs import individual_finding_comment_and_fix
from njit_auditor.rules.pdf_title_capitalization import (
    check_njit_title_case_phrase,
    title_case_diagnostic_details,
)
from njit_auditor.title_case_student_preview import title_case_comment_and_fix


@pytest.mark.parametrize(
    "title,expected",
    [
        (
            'Across This Dataset, (Across That Sample) And The Last Trial Under',
            [
                ("Across", "across", "preposition"),
                ("And", "and", "conjunction"),
                ("The", "the", "article"),
                ("Under", "under", "preposition"),
            ],
        ),
        (
            "Results According\nto This Model: Across That Interval",
            [("According", "according", "part of a preposition")],
        ),
        (
            "Results With EV, LRU, iPhone, and State-of-the-Art Tools (n = 12)",
            [("With", "with", "preposition")],
        ),
        (
            "Results Relative to LRU by Family",
            [("Relative", "relative", "part of a preposition")],
        ),
        ("Results on the Inside of This Model", []),
        ("Results at Inside Research", []),
        ("the Results: the Next Trial", [("the", "The", None), ("the", "The", None)]),
        ("Results ‘Across’ This Study", [("Across", "across", "preposition")]),
    ],
)
def test_title_word_categories_and_exemptions(
    title: str, expected: list[tuple[str, str, str | None]]
) -> None:
    actual = check_njit_title_case_phrase(title, protected_words=frozenset({"inside"})) if (
        title == "Results at Inside Research"
    ) else check_njit_title_case_phrase(title)
    assert [(item["word"], item["expected"], item.get("category")) for item in actual] == expected


def _write_controls(path: Path) -> None:
    with fitz.open() as pdf:
        for heading in ("TABLE OF CONTENTS", "LIST OF TABLES"):
            page = pdf.new_page(width=612, height=792)
            page.insert_text((220, 85), heading, fontname="tibo", fontsize=14)
            if heading == "TABLE OF CONTENTS":
                titles = [
                    ("1 INTRODUCTION",), ("1.1 Across This Network Across the Test Sites",),
                    ("1.2 Results on the Reference Set",), ("1.3 Review of the Last Trial",),
                ]
            else:
                titles = [
                    ("Table 1.1 Feedback Across This Study", "And Against That Baseline"),
                    ("Table 1.2 Trial Counts in the Reference Set",),
                    ("Table 1.3 Observed Gaps Relative to LRU by Family",),
                ]
            for index, rows in enumerate(titles):
                y = 132 + index * 42
                x = 128 if heading == "TABLE OF CONTENTS" and index else 108
                page.insert_text((x, y), rows[0], fontname="tiro", fontsize=12)
                if len(rows) > 1:
                    y += 18
                    page.insert_text((170, y), rows[1], fontname="tiro", fontsize=12)
                page.insert_text((450, y), ". . . . .       " + str(10 + index), fontsize=12)

        page = pdf.new_page(width=612, height=792)
        page.insert_text(
            (108, 132), "1.1 Sampling Across This Network Across the Test Sites", fontname="tibo"
        )
        page.insert_text((108, 178), "We measured performance across this entire study.")
        page = pdf.new_page(width=612, height=792)
        page.insert_text((108, 210), "Table 1.1 Feedback Across This Study And That Trial")
        page.insert_text((110, 250), "Model              Score         Precision")
        page.insert_text((110, 270), "Control             10            8")
        pdf.save(path)


def _target_words(source: Path, finding: AuditFinding) -> list[str]:
    with fitz.open(source) as pdf:
        assert finding.page is not None
        words = pdf[finding.page - 1].get_text("words")
        return [
            " ".join(word[4] for word in words if (
                fitz.Point((word[0] + word[2]) / 2, (word[1] + word[3]) / 2) in fitz.Rect(box)
            ))
            for box in parse_highlight_bboxes_from_details(
                finding.details, rule_id=finding.rule_id, issue_type=finding.details["issue_type"]
            )
        ]


def test_audit_highlights_exact_occurrences_in_lists_headings_and_captions(tmp_path: Path) -> None:
    source = tmp_path / "case.pdf"
    _write_controls(source)
    findings = run_pdf_audit_full(source)
    diagnoses = {
        (finding.rule_id, finding.page, finding.details["title_case_subject"]): finding
        for finding in findings if "title_case_changes" in finding.details
    }
    toc = diagnoses["P024", 1, "Level 2 table of contents entry"]
    assert _target_words(source, toc) == ["Across"]
    assert toc.details["title_case_corrected"] == "Across This Network across the Test Sites"
    lot = [f for f in findings if f.details.get("title_case_subject") == "List of Tables title"]
    wrapped = next(f for f in lot if "Against" in f.details["title_case_changes"])
    assert _target_words(source, wrapped) == ["Across", "And", "Against"]
    assert wrapped.details["title_case_corrected"] == (
        "Feedback across This Study and against That Baseline"
    )
    assert _target_words(source, diagnoses["P020", 3, "Level 2 heading"]) == ["Across", "Across"]
    assert _target_words(source, diagnoses["P017", 4, "table title"]) == ["Across", "And"]
    acronym = next(f for f in lot if "Relative" in f.details["title_case_changes"])
    assert _target_words(source, acronym) == ["Relative"]
    assert "LRU" in acronym.details["title_case_corrected"]


def test_wrapped_body_heading_includes_the_word_after_the_wrap(tmp_path: Path) -> None:
    source = tmp_path / "wrapped-heading.pdf"
    with fitz.open() as pdf:
        page = pdf.new_page(width=612, height=792)
        page.insert_text(
            (108, 132), "1.1 Comparison Across This Network\nUnder That Load",
            fontname="tibo", fontsize=12,
        )
        pdf.save(source)
    finding = next(f for f in run_pdf_audit_full(source) if f.rule_id == "P020")
    assert _target_words(source, finding) == ["Across", "Under"]
    assert finding.details["title_case_corrected"] == (
        "1.1 Comparison across This Network under That Load"
    )


def test_report_and_downloads_publish_the_same_word_advice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from njit_auditor import web_app

    monkeypatch.setenv("NJIT_AUDITOR_WEB_RUNTIME_DIR", str(tmp_path / "web_audits"))
    monkeypatch.setattr(web_app, "RUNTIME_DIR", tmp_path / "web_audits")
    monkeypatch.setattr(web_app, "_jobs", {})
    client, web = TestClient(web_app.app), web_app
    source = tmp_path / "repeat.pdf"
    title = "Results Across This Network Across That Dataset"
    with fitz.open() as pdf:
        page = pdf.new_page(width=612, height=792)
        page.insert_text((108, 132), "1.1 " + title, fontname="tibo")
        pdf.save(source)
    finding = next(f for f in run_pdf_audit_full(source) if f.rule_id == "P020")
    assert _target_words(source, finding) == ["Across", "Across"]
    diagnostic = title_case_comment_and_fix(finding.details)
    assert diagnostic == individual_finding_comment_and_fix(
        "P020", finding.details["issue_type"], severity="WARNING", page=1, details=finding.details
    )
    job_id = _inject_complete_job_with_findings(
        web, tmp_path, findings=[finding], file_name=source.name, audit_type="pdf", page_count=1
    )
    (web.RUNTIME_DIR / job_id / "upload.pdf").write_bytes(source.read_bytes())
    result = client.get(f"/audits/{job_id}")
    assert result.status_code == 200
    rendered = html.unescape(result.text)
    correction = "Results across This Network across That Dataset"
    assert "“Across” → “across” (preposition), “Across” → “across” (preposition)" in rendered
    assert correction in rendered
    response = client.get(f"/audits/{job_id}/download/comments.pdf")
    assert response.status_code == 200
    with fitz.open(stream=response.content) as pdf:
        text = " ".join(" ".join(page.get_text().split()) for page in pdf)
        assert "“Across” → “across” (preposition)" in text
        assert correction in text
    link = next(link for link in extract_audit_pdf_links(rendered) if "highlighted-page" in link)
    response = client.get(link)
    assert response.status_code == 200
    with fitz.open(stream=response.content) as pdf:
        page = pdf[0]
        boxes = list(page.annots() or [])
        assert len(boxes) == 2
        assert all(page.get_textbox(annot.rect).strip() == "Across" for annot in boxes)


def test_unverified_geometry_keeps_word_advice_without_guessing(tmp_path: Path) -> None:
    source = tmp_path / "ambiguous.pdf"
    text = "Results Across This Network"
    with fitz.open() as pdf:
        page = pdf.new_page()
        page.insert_text((100, 100), text + " " + text)
        pdf.save(source)
    from njit_auditor.pdf_models import BBox

    details = title_case_diagnostic_details(
        text, check_njit_title_case_phrase(text), subject="table title",
        title_bbox=BBox(x0=90, y0=80, x1=500, y1=110),
    )
    finding = AuditFinding(
        rule_id="P017", severity=Severity.WARNING, page=1, message="Case",
        details=details | {"bbox": "90,80,500,110"},
    )
    attach_title_case_word_highlights(str(source), [finding])
    assert not parse_highlight_bboxes_from_details(finding.details, rule_id="P017")
    assert "“Across” → “across”" in title_case_comment_and_fix(finding.details)[0]
    assert not any(key.startswith("_title_case") for key in finding.details)

def test_table_title_preserves_extracted_whitespace_spans(tmp_path: Path) -> None:
    path = tmp_path / "table-title.pdf"
    with fitz.open() as pdf:
        page = pdf.new_page()
        x = 108.0
        for text, font in (
            ("Table 1.1 Properties", "tiro"), (" ", "hebo"), ("Across Several Models", "tiro"),
        ):
            page.insert_text((x, 120), text, fontname=font, fontsize=12)
            x += fitz.get_text_length(text, fontname=font, fontsize=12)
        pdf.save(path)
    finding, = [f for f in run_pdf_audit_full(path) if f.rule_id == "P017"]
    assert finding.details["flagged_word"] == "Across"
    assert finding.details["title_case_context"] == "Properties Across Several Models"
    diagnostic = title_case_comment_and_fix(finding.details)
    assert diagnostic and "“Across” → “across”" in diagnostic[1]
    assert _target_words(path, finding) == ["Across"]
