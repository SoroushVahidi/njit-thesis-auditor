"""A duplicated final citation is grounds to review attribution placement."""

from pathlib import Path

import pymupdf
import pytest

from njit_auditor.models import AuditFinding
from njit_auditor.pdf_layout import load_pdf_layout
from njit_auditor.rules.pdf_captions import check_pdf_captions


def _review(tmp_path: Path, kind: str = "Figure", case: str = "") -> list[AuditFinding]:
    path = tmp_path / "citations.pdf"
    title = "Regional Temperature Measurements"
    marker = "[4]" if kind == "Table" else "[4]."
    if case == "internal":
        marker = "[4] by year."
    if case == "multiple":
        title = "Regional [3] Temperature Measurements"
    with pymupdf.open() as pdf:
        for _ in range(8):
            pdf.new_page(width=612, height=792)
        page = pdf[0]
        page.insert_text((215, 90), f"LIST OF {kind.upper()}S", fontname="Times-Bold", fontsize=14)
        listed = "Annual Temperature Measurements" if case == "other" else title
        page.insert_text((108, 150), "1.1  " + listed, fontsize=12)
        x = 108 + pymupdf.get_text_length("1.1  " + listed, fontsize=12) + 4
        page.insert_text((x, 150), "[5]." if case == "different" else marker,
                         fontname="Times-Roman", fontsize=12)
        page.insert_text((425, 150), "................. 3", fontsize=12)
        page.insert_text((108, 180), "1.2  Other Measurements ............. 4", fontsize=12)
        pdf[1].insert_text((108, 160), "CHAPTER 1 Introduction", fontsize=14)
        page = pdf[2]
        page.insert_text((108, 350), kind + " 1.1", fontname="Times-Bold", fontsize=12)
        left = 165 if kind == "Figure" else 160
        page.insert_text((left, 350), title, fontsize=12)
        x = left + pymupdf.get_text_length(title, fontsize=12) + 4
        if case == "separate":
            page.insert_text((108, 375), "Source: [4].", fontsize=10)
        else:
            page.insert_text((x, 350), marker, fontname="Times-Roman", fontsize=12)
        page = pdf[6]
        page.insert_text((260, 90), "REFERENCES", fontsize=12)
        if case != "unverified":
            page.insert_text((108, 145), "[4] Example entry for the demonstration.", fontsize=12)
        if case == "ambiguous":
            page.insert_text((108, 170), "[4] Another entry with the same number.", fontsize=12)
        pdf.save(path)
    return [
        f for f in check_pdf_captions(load_pdf_layout(str(path)))
        if f.details["issue_type"] == "caption_source_repeated_in_list"
    ]


@pytest.mark.parametrize("kind", ["Figure", "Table"])
def test_review_both_final_markers_and_keep_attribution(tmp_path: Path, kind: str) -> None:
    findings = _review(tmp_path, kind)
    assert sorted(f.page for f in findings if f.page) == [1, 3]
    for finding in findings:
        assert finding.rule_id == "P017"
        assert "If" in finding.details["suggested_fix"]
        assert "below" in finding.details["suggested_fix"]
        left, _, right, _ = map(float, finding.details["bbox"].split(","))
        assert 0 < right - left < 30
        assert "Regional" not in str(finding.details)


@pytest.mark.parametrize("case", [
    "separate", "other", "different", "internal", "multiple", "unverified", "ambiguous",
])
def test_do_not_relocate_ordinary_or_unverified_citations(tmp_path: Path, case: str) -> None:
    assert _review(tmp_path, case=case) == []
