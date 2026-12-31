"""A matching chapter in a continuous contents section can establish wrap pitch."""

from pathlib import Path

import pymupdf
import pytest

from njit_auditor.models import AuditFinding
from njit_auditor.pdf_layout import load_pdf_layout
from njit_auditor.rules.pdf_toc_list_wrapped_spacing import check_pdf_toc_list_wrapped_spacing


def _chapters(tmp_path: Path, case: str = "") -> list[AuditFinding]:
    path = tmp_path / "chapters.pdf"
    with pymupdf.open() as pdf:
        for index in range(2):
            if index and case == "interrupted":
                pdf.new_page(width=612, height=792)
            page = pdf.new_page(width=612, height=792)
            heading = "LIST OF TABLES" if index and case == "list" else "TABLE OF CONTENTS"
            page.insert_text((220, 86), heading, fontsize=14)
            chapter = 2 + index
            page.insert_text((108, 154), str(chapter), fontsize=12)
            font = "Times-Roman" if index and case == "font" else "Helvetica"
            page.insert_text((126, 154), "OBSERVATIONS ACROSS", fontname=font, fontsize=12)
            pitch = 14 if index else 20
            if case == "single":
                pitch = 14
            if case == "no-single":
                pitch = 20
            if index:
                # A second title fragment breaks the physical-line pair.
                page.insert_text((345, 154), "SEVERAL", fontsize=12, fontname=font)
            x = 164 if index and case == "indent" else 140
            page.insert_text((x, 154 + pitch), "SAMPLING LOCATIONS", fontsize=12, fontname=font)
            if not index and case == "three":
                pitch += 20
                page.insert_text((x, 154 + pitch), "DURING WINTER", fontsize=12)
            if not index or case != "no-folio":
                page.insert_text((528, 154 + pitch), str(chapter * 10), fontsize=12)
            page.insert_text((126, 206), f"{chapter}.1 Measurement Methods", fontsize=12)
            page.insert_text((528, 206), str(chapter * 10 + 1), fontsize=12)
            page.insert_text((126, 230), f"{chapter}.2 Additional Examples", fontsize=12)
            page.insert_text((528, 230), str(chapter * 10 + 2), fontsize=12)
        pdf.save(path)
    return check_pdf_toc_list_wrapped_spacing(load_pdf_layout(str(path)))


@pytest.mark.parametrize("case", ["two", "three"])
def test_matching_chapter_peer_supplies_pitch_for_wide_wrap_only(
    tmp_path: Path, case: str,
) -> None:
    finding, = _chapters(tmp_path, case)
    assert finding.rule_id == "P032" and finding.page == 1
    assert finding.details["entry_kind"] == "toc_level_1"
    boxes = finding.details["highlight_bboxes"].split(" | ")
    assert len(boxes) == 2
    assert [float(box.split(",")[0]) for box in boxes] == [126, 140]


@pytest.mark.parametrize("case", [
    "single", "no-single", "font", "indent", "list", "no-folio", "interrupted",
])
def test_no_cross_format_or_cross_section_calibration(tmp_path: Path, case: str) -> None:
    assert not _chapters(tmp_path, case)
