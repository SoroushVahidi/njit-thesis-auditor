"""Use independently confirmed list words without relaxing margin-note exclusion."""

from __future__ import annotations

import pymupdf
import pytest

from njit_auditor.models import AuditFinding
from njit_auditor.pdf_layout import load_pdf_layout
from njit_auditor.pdf_title_case_highlights import attach_title_case_word_highlights
from njit_auditor.report_outputs import audit_findings_to_json_dict
from njit_auditor.report_view import build_report_view
from njit_auditor.rules.pdf_toc_list_formatting import check_pdf_toc_list_formatting
from njit_auditor.web_app import _highlight_boxes_by_page

_HEAD = "Comparison of model Outputs for Several"
_TAIL = "Across Different Measurements in Several Example Groups"
_TITLE = f"{_HEAD} regions {_TAIL}"


def _example(
    *, suffix: str = " .... 15", number: str = "2.1", folio: str = "15",
    body: str = _TITLE, duplicate: bool = False, fragment: str = "regions",
) -> AuditFinding:
    with pymupdf.open() as doc:
        page = doc.new_page(width=612, height=792)
        page.insert_text((250, 90), "LIST OF TABLES", fontname="Times-Bold")
        page.insert_text((108, 135), "2.1")
        page.insert_text((140, 135), _HEAD)
        page.insert_text((375, 135), fragment)
        page.insert_text((150, 149), _TAIL + suffix)
        for i in range(2, 7):
            page.insert_text((108, 140 + i * 25), f"2.{i} Other Model Results .... {14 + i}")
        for _ in range(2 if duplicate else 1):
            page = doc.new_page(width=612, height=792)
            page.insert_text((108, 160), f"Table {number} {body}", fontsize=8)
            page.insert_text((306, 755), folio, fontsize=12)
        data = doc.tobytes()
    findings = check_pdf_toc_list_formatting(load_pdf_layout(data))
    (finding,) = [f for f in findings if f.details["issue_type"] == "list_of_tables_title_case"]
    assert finding.details["entry_index"] == "0"
    attach_title_case_word_highlights(data, [finding])
    return finding


@pytest.mark.parametrize("suffix", [" .... 15", "15"])
def test_wrapped_table_title_recovers_authored_words_and_glyphs(suffix: str) -> None:
    finding = _example(suffix=suffix)
    assert finding.details["title_case_context"] == _TITLE
    assert "Regions" in finding.details["title_case_corrected"]
    report = audit_findings_to_json_dict([finding], {"audit_type": "pdf"})
    (card,) = build_report_view(report).findings
    assert card.page == 1 and card.has_highlight
    assert f"2.1 {_HEAD} regions Across" in card.location_label
    boxes = _highlight_boxes_by_page(report["findings"])[1]
    assert any(140 < b[0] < 350 and b[1] < 135 < b[3] for b in boxes)
    assert any(b[0] == 375 and b[1] < 135 < b[3] for b in boxes)


@pytest.mark.parametrize("case", ["number", "folio", "mismatch", "duplicate", "margin"])
def test_unconfirmed_text_never_enters_the_diagnostic(case: str) -> None:
    finding = _example(
        number="2.2" if case == "number" else "2.1",
        folio="16" if case == "folio" else "15",
        body=_TITLE.replace("regions", "Regions") if case == "mismatch" else _TITLE,
        duplicate=case == "duplicate",
        fragment="annotation" if case == "margin" else "regions",
    )
    assert finding.details["title_case_context"] == f"{_HEAD} {_TAIL}"
    assert "model" in finding.details["title_case_changes"]
    assert "highlight_bboxes" not in finding.details
    assert "regions" not in finding.details["line_preview"]
    assert "annotation" not in finding.details["line_preview"]


@pytest.mark.parametrize(
    ("captions", "folio", "fragment", "leader", "confirmed"),
    [
        (["Figure"], "15", "Regional", 50, True),
        (["Table", "Figure"], "15", "Regional", 50, True),
        (["Table"], "15", "Regional", 50, False),
        (["Figure", "Figure"], "15", "Regional", 50, False),
        (["Figure"], "16", "Regional", 50, False),
        (["Figure"], "15", "Comment", 50, False),
        (["Figure"], "15", "Regional", 4, False),  # outside the measured entry
    ],
)
def test_figure_location_requires_the_same_printed_description(
    captions: list[str], folio: str, fragment: str, leader: int, confirmed: bool,
) -> None:
    head = "Seasonal Changes in Average"
    tail = "Rainfall Across Coastal Cities"
    with pymupdf.open() as doc:
        page = doc.new_page(width=612, height=792)
        page.insert_text((250, 90), "LIST OF FIGURES", fontname="Times-Bold")
        page.insert_text((108, 135), "2.1")
        page.insert_text((140, 135), head)
        page.insert_text((375, 135), fragment)
        page.insert_text((150, 149), f"{tail} {'.' * leader} 15")
        for i in range(2, 7):
            page.insert_text((108, 140 + i * 25), f"2.{i} Other model results .... {14 + i}")
        for kind in captions:
            page = doc.new_page(width=612, height=792)
            page.insert_text((108, 160), f"{kind} 2.1 {head} Regional {tail}", fontsize=8)
            page.insert_text((108, 250), "The average rainfall changes across coastal cities.")
            page.insert_text((306, 755), folio, fontsize=12)
        findings = check_pdf_toc_list_formatting(load_pdf_layout(doc.tobytes()))
    (finding,) = [f for f in findings if f.details["issue_type"] == "list_of_figures_title_case"]
    assert finding.details["expected_or_reason"] == "figure_description_sentence_case"
    report = audit_findings_to_json_dict([finding], {"audit_type": "pdf"})
    (card,) = build_report_view(report).findings
    assert card.page == 1 and card.has_highlight
    assert "Comment" not in card.location_label
    assert ("Average Regional Rainfall" in card.location_label) is confirmed
    assert ("Average Rainfall" in card.location_label) is not confirmed
