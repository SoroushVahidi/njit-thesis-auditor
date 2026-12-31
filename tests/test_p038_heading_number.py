"""Check plural front-matter wording independently of section presence."""

from __future__ import annotations

import pymupdf
import pytest

from njit_auditor.models import AuditFinding
from njit_auditor.pdf_layout import load_pdf_layout
from njit_auditor.report_outputs import audit_findings_to_json_dict
from njit_auditor.report_view import build_report_view
from njit_auditor.rules.pdf_frontmatter_heading_gate import resolve_gate_heading_from_line
from njit_auditor.rules.pdf_frontmatter_headings import check_pdf_frontmatter_headings


def _check(
    title: str,
    *,
    bold: bool = True,
    y: int = 90,
    body: bool = False,
    extra: tuple[int, int, str] | None = None,
) -> list[AuditFinding]:
    with pymupdf.open() as doc:
        for heading in ("APPROVAL PAGE", "BIOGRAPHICAL SKETCH"):
            doc.new_page().insert_text((210, 90), heading)
        page = doc.new_page()
        page.insert_text((245, y), title, fontname="Times-Bold" if bold else "Times-Roman")
        if extra:
            x0, y0, text = extra
            page.insert_text((x0, y0), text)
        page.insert_text((108, 320), "This is the paragraph below the heading.")
        doc.new_page().insert_text((230, 90), "TABLE OF CONTENTS")
        doc.new_page().insert_text((250, 90), "CHAPTER 1")
        if body:
            doc.new_page().insert_text((240, 90), "ACKNOWLEDGMENT", fontname="Times-Bold")
        model = load_pdf_layout(doc.tobytes())
    return check_pdf_frontmatter_headings(model)


@pytest.mark.parametrize("word", ["ACKNOWLEDGMENT", "ACKNOWLEDGEMENT"])
def test_singular_heading_is_present_with_a_precise_plural_fix(word: str) -> None:
    findings = _check(word)
    (finding,) = findings
    assert finding.rule_id == "P038" and finding.page == 3
    assert finding.details["issue_type"] == "heading_phrase_not_exact"
    assert finding.details["section_key"] == "acknowledgements"
    assert finding.details["observed_heading_normalized"] == word
    assert finding.details["expected_heading"] == "ACKNOWLEDGEMENTS"
    assert resolve_gate_heading_from_line(word) is None
    report = audit_findings_to_json_dict(findings, {"audit_type": "pdf"})
    (card,) = build_report_view(report).findings
    assert card.has_highlight and card.page == 3
    assert card.bbox is not None and card.bbox[1] < 90 < card.bbox[3]
    assert "plural" in card.polished_comment.lower()
    assert "ACKNOWLEDGMENTS" in card.suggested_fix
    assert "ACKNOWLEDGEMENTS" in card.suggested_fix


@pytest.mark.parametrize("plural", ["ACKNOWLEDGMENTS", "ACKNOWLEDGEMENTS"])
def test_plural_and_singular_body_heading_are_not_phrase_defects(plural: str) -> None:
    assert _check(plural, body=True) == []


@pytest.mark.parametrize(
    "line",
    ["Acknowledgment", "ACKNOWLEDGMENT OF SUPPORT", "ACKNOWLEDGMENT .... vi"],
)
def test_other_lines_do_not_trigger_plural_advice(line: str) -> None:
    assert all(f.details["issue_type"] != "heading_phrase_not_exact" for f in _check(line))


def test_avoid_lower_page_prose_running_text_and_fragmented_rows() -> None:
    assert not _check("ACKNOWLEDGMENT", y=230)
    assert not _check("ACKNOWLEDGMENT", bold=False)
    assert not _check("ACKNOWLEDGMENT", extra=(510, 90, "vii"))
    assert not _check("ACKNOWLEDGMENT", extra=(220, 65, "OTHER HEADING"))


def test_absent_section_still_reports_missing() -> None:
    (finding,) = _check("OTHER MATERIAL")
    assert finding.details["issue_type"] == "required_heading_missing"
    assert finding.details["section_key"] == "acknowledgements"
    assert finding.page is None
