"""Repeated heading guidance must survive each student-facing export."""

from pathlib import Path

import pymupdf
import pytest

from njit_auditor.pdf_layout import load_pdf_layout
from njit_auditor.report_outputs import (
    MAX_DETAIL_TEXT_LEN,
    audit_findings_to_json_dict,
    write_markdown_report,
)
from njit_auditor.report_text import write_text_report
from njit_auditor.report_view import build_report_view
from njit_auditor.rules.pdf_toc_title_structure import check_pdf_toc_title_structure


@pytest.mark.parametrize("repeats", [1, 2, 6, 7])
def test_repeat_advice_preserves_the_condition_and_chapter_structure(
    repeats: int,
    tmp_path: Path,
) -> None:
    title = "Results and Discussion"
    numbers = [f"{n}.1" for n in range(7, 7 + repeats)]
    with pymupdf.open() as doc:
        doc.new_page()
        page = doc.new_page(width=612, height=792)
        page.insert_text((180, 80), "TABLE OF CONTENTS", fontname="Times-Bold")
        for index in range(8):
            label = f"{numbers[index]} {title}" if index < repeats else f"{7 + index}.1 Local topic"
            page.insert_text((138, 140 + 25 * index), f"{label} .... {20 + index}", fontsize=10)
        findings = check_pdf_toc_title_structure(load_pdf_layout(doc.tobytes()))

    if repeats == 1:
        assert not findings
        return
    (finding,) = findings
    fix = finding.details["suggested_fix"]
    sections = ", ".join(numbers)
    assert finding.details["section_numbers"] == sections
    assert finding.details["occurrence_count"] == str(repeats)
    report = audit_findings_to_json_dict(findings, {"audit_type": "pdf"})
    (card,) = build_report_view(report).findings
    assert card.has_highlight
    assert report["findings"][0]["details"]["suggested_fix"] == fix == card.suggested_fix
    assert title in fix and "only if" in fix and "chapter structure" in fix
    if repeats == 6:
        assert len(fix) == MAX_DETAIL_TEXT_LEN
    if repeats <= 6:
        assert sections in fix
    else:
        assert numbers[0] not in fix
        assert report["findings"][0]["details"]["section_numbers"] == sections
    for writer, extension in [(write_text_report, "txt"), (write_markdown_report, "md")]:
        path = tmp_path / f"toc.{extension}"
        writer(findings, {"audit_type": "pdf"}, path)
        assert fix in " ".join(path.read_text(encoding="utf-8").split())
