"""First-line indentation on uniformly spaced acknowledgments pages."""

from pathlib import Path

import pymupdf
import pytest

from njit_auditor.models import AuditFinding
from njit_auditor.pdf_layout import load_pdf_layout
from njit_auditor.rules.pdf_acknowledgements_indentation import (
    check_pdf_acknowledgements_indentation,
)


def _check(
    tmp_path: Path,
    *,
    heading: str = "ACKNOWLEDGMENTS",
    first: float = 138,
    later: float = 138,
    break_y: float = 178,
    end: str = ".",
    wrap: float = 108,
) -> list[AuditFinding]:
    path = tmp_path / "thanks.pdf"
    with pymupdf.open() as doc:
        page = doc.new_page(width=612, height=792)
        page.insert_text((235, 90), heading, fontname="Times-Bold")
        page.insert_text((first, 130), "The project benefited from the generous help")
        page.insert_text((108, 154), "of our many collaborators" + end)
        page.insert_text((later, break_y), "The laboratory staff also assisted with")
        page.insert_text((wrap, break_y + 24), "our instrument calibration and repairs.")
        doc.save(path)
    return check_pdf_acknowledgements_indentation(load_pdf_layout(str(path)))


@pytest.mark.parametrize("heading", ["ACKNOWLEDGMENTS", "ACKNOWLEDGEMENTS"])
@pytest.mark.parametrize("break_y", [178, 220])
def test_opening_and_anchor(tmp_path: Path, heading: str, break_y: int) -> None:
    finding, = _check(tmp_path, heading=heading, break_y=break_y)
    assert finding.details["source_q_rule_id"] == "Q044"
    assert finding.details["indent_delta_points"] == "30.0"
    assert float(finding.details["bbox"].split(",")[0]) == pytest.approx(138)


@pytest.mark.parametrize(
    "options",
    [
        {"first": 108},
        {"first": 126},
        {"later": 125},
        {"end": ","},
        {"wrap": 138},
        {"heading": "ACKNOWLEDGMENTS AND SUPPORT"},
        {"heading": "ACKNOWLEDGMENTS (continued)"},
    ],
)
def test_no_opening_warning(tmp_path: Path, options: dict) -> None:
    assert not _check(tmp_path, **options)


def test_later_boundary_and_separate_flush_paragraph(tmp_path: Path) -> None:
    assert len(_check(tmp_path, later=126)) == 1
    finding, = _check(tmp_path, first=108, later=108, break_y=220)
    assert finding.details["source_q_rule_id"] == "Q045"
    assert float(finding.details["bbox"].split(",")[0]) == pytest.approx(108)


@pytest.mark.parametrize("later", [108, 144])
def test_uniform_wide_pitch_keeps_wraps_and_real_break(tmp_path: Path, later: int) -> None:
    path = tmp_path / "wide.pdf"
    with pymupdf.open() as doc:
        page = doc.new_page(width=612, height=792)
        page.insert_text((235, 90), "ACKNOWLEDGMENTS", fontname="Times-Bold")
        for index, (x, text) in enumerate([
            (108, "I appreciate the steady efforts of the"),
            (108, "Regional Science Foundation and the"),
            (108, "other sponsors of this project."),
            (later, "I also appreciate the assistance of"),
            (108, "the technicians in our laboratory."),
        ]):
            page.insert_text((x, 120 + 32.0 * index), text, fontname="Times-Roman", fontsize=12)
        doc.save(path)
    findings = check_pdf_acknowledgements_indentation(load_pdf_layout(str(path)))
    if later == 108:
        finding, = findings
        assert finding.details["source_q_rule_id"] == "Q045"
        assert finding.details["paragraph_index"] == "1"
    else:
        assert not findings
