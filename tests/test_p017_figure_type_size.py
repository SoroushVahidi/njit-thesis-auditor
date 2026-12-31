"""Compare a styled figure description with its matching List of Figures entry."""

from pathlib import Path

import pymupdf
import pytest

from njit_auditor.models import AuditFinding
from njit_auditor.pdf_layout import load_pdf_layout
from njit_auditor.rules.pdf_captions import check_pdf_captions


def _findings(
    path: Path, *, body: float = 10.9, listed: float = 10.9, label: float = 12,
    number: str = "1.1", different: bool = False, raised: bool = False,
    bold: bool = True, heading: str = "LIST OF FIGURES",
) -> list[AuditFinding]:
    text = "Observed concentrations across sampling locations."
    with pymupdf.open() as pdf:
        page = pdf.new_page(width=612, height=792)
        page.insert_text((220, 80), heading, fontsize=12, fontname="Times-Bold")
        page.insert_text((108, 150), number, fontsize=label)
        title = "Other measurements." if different else text
        page.insert_text((145, 150), title, fontsize=listed)
        page.insert_text((430, 150), ".................. 8", fontsize=12)
        page.insert_text((108, 175), "1.2  Seasonal trends. .................. 9", fontsize=12)
        page = pdf.new_page(width=612, height=792)
        page.insert_text(
            (108, 380), "Figure 1.1", fontname="Times-Bold" if bold else "Times-Roman",
            fontsize=label,
        )
        page.insert_text((165, 376 if raised else 380), text, fontsize=body)
        page.insert_text((108, 400), "Source: sample data.", fontsize=9)
        pdf.save(path)
    return [
        f for f in check_pdf_captions(load_pdf_layout(str(path)))
        if f.details["issue_type"] == "figure_description_small_type"
    ]


def test_size_findings_target_description_prose_only(tmp_path: Path) -> None:
    findings = _findings(tmp_path / "sample.pdf")
    assert sorted(f.page for f in findings if f.page) == [1, 2]
    for finding in findings:
        assert finding.rule_id == "P017"
        assert "12" in finding.details["suggested_fix"]
        left, _, right, bottom = map(float, finding.details["bbox"].split(","))
        assert left == (145 if finding.page == 1 else 165)
        assert right < 430 and bottom < 390


@pytest.mark.parametrize("case", [
    "boundary", "normal", "small-label", "wrong-number", "wrong-text", "no-bold",
    "other-list", "script", "normal-list", "normal-body",
])
def test_size_requires_confirmed_matching_small_prose(tmp_path: Path, case: str) -> None:
    size = 11.0 if case == "boundary" else 12.0 if case == "normal" else 10.9
    assert _findings(
        tmp_path / "sample.pdf",
        body=12 if case == "normal-body" else size,
        listed=12 if case == "normal-list" else size,
        label=10.9 if case == "small-label" else 12,
        number="1.3" if case == "wrong-number" else "1.1",
        different=case == "wrong-text", raised=case == "script", bold=case != "no-bold",
        heading="LIST OF TABLES" if case == "other-list" else "LIST OF FIGURES",
    ) == []
