"""Compare the opening reference gap with this page's measured separators."""

from pathlib import Path

import pymupdf
import pytest

from njit_auditor.models import AuditFinding
from njit_auditor.pdf_layout import load_pdf_layout
from njit_auditor.rules.pdf_references_citations_structural import (
    check_pdf_references_citations_structural,
)


def _check(
    tmp_path: Path, *, opening: float = 24, inside: float = 24, between: float = 30,
    count: int = 6, mixed: bool = False, prefatory: bool = False, size: float = 12,
) -> list[AuditFinding]:
    path = tmp_path / "heading.pdf"
    with pymupdf.open() as pdf:
        for _ in range(8):
            pdf.new_page(width=612, height=792)
        pdf[0].insert_text((108, 144), "CHAPTER 1 Introduction", fontsize=14)
        page = pdf[6]
        page.insert_text((275, 90), "REFERENCES", fontname="Times-Bold", fontsize=size)
        y = 90 + opening
        if prefatory:
            page.insert_text((108, y), "An explanatory line before the first entry.", fontsize=size)
            y += inside
        for index in range(count):
            page.insert_text((108, y), f"[{index + 1}] Synthetic reference details,", fontsize=size)
            y += 14 if mixed and index == 1 else inside
            page.insert_text((138, y), "additional placeholder information.", fontsize=size)
            y += between
        pdf.save(path)
    return check_pdf_references_citations_structural(load_pdf_layout(str(path)))


@pytest.mark.parametrize("size", [10, 12, 14])
def test_heading_gap_is_independent_of_entry_wraps(tmp_path: Path, size: float) -> None:
    findings = _check(tmp_path, size=size, inside=2 * size, opening=2 * size, between=2.5 * size)
    assert any(f.details["issue_type"] == "references_entry_not_single_spaced" for f in findings)
    gap, = [f for f in findings if f.details["issue_type"] == "references_heading_gap_missing"]
    assert gap.rule_id == "P064" and gap.page == 7
    assert float(gap.details["heading_pitch_pt"]) == 2 * size
    assert float(gap.details["bbox"].split(",")[3]) < 100
    assert "blank line" in gap.details["suggested_fix"]


@pytest.mark.parametrize("case", [
    "separated", "normal-wrap", "same-separator", "few-entries", "mixed", "preface",
])
def test_heading_gap_requires_a_distinct_local_pattern(tmp_path: Path, case: str) -> None:
    findings = _check(
        tmp_path, opening=48 if case == "separated" else 24,
        inside=14 if case == "normal-wrap" else 24,
        between=24 if case == "same-separator" else 30,
        count=4 if case == "few-entries" else 6,
        mixed=case == "mixed", prefatory=case == "preface",
    )
    assert not any(f.details["issue_type"] == "references_heading_gap_missing" for f in findings)
