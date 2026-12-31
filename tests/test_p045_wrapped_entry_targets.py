"""Web highlights for publication entries with excessive internal line spacing."""

from __future__ import annotations

from pathlib import Path

import pymupdf
import pytest

from njit_auditor.pdf_layout import load_pdf_layout
from njit_auditor.report_outputs import audit_findings_to_json_dict
from njit_auditor.rules.pdf_biosketch_publication_layout import (
    check_pdf_biosketch_publication_layout,
)
from njit_auditor.web_app import _highlight_boxes_by_page

_WRAPPED = "biosketch_publication_wrapped_line_spacing_not_single"
_NUMBERED = "biosketch_publication_entry_numbered"


@pytest.mark.parametrize(
    ("pitches", "numbered", "affected"),
    [
        ((24.0, 24.0), True, (0, 1)),
        ((23.0, 14.0, 25.0), False, (0, 2)),
        ((14.0, 24.0, 14.0), True, (1,)),
        ((19.1, 19.3, 19.1, 19.3), False, (1, 3)),
        ((14.0, 14.0), False, ()),
    ],
)
def test_wrapped_entry_targets_in_web_report(
    tmp_path: Path,
    pitches: tuple[float, ...],
    numbered: bool,
    affected: tuple[int, ...],
) -> None:
    path = tmp_path / "entries.pdf"
    with pymupdf.open() as doc:
        page = doc.new_page(width=612, height=792)
        page.insert_text((210, 74), "BIOGRAPHICAL SKETCH", fontsize=14)
        page.insert_text((108, 110), "Publications:", fontsize=12)
        for index, pitch in enumerate(pitches):
            start = 145 + index * 66
            label = f"[{index + 1}] " if numbered else ""
            page.insert_text((108, start), label + "Synthetic publication title", fontsize=12)
            page.insert_text((136, start + pitch), "Continuation of this entry.", fontsize=12)
        doc.save(path)

    findings = check_pdf_biosketch_publication_layout(load_pdf_layout(str(path)))
    report = audit_findings_to_json_dict(findings, {"audit_type": "pdf"})
    issues = [row["details"]["issue_type"] for row in report["findings"]]
    assert issues == ([_NUMBERED] if numbered else []) + ([_WRAPPED] if affected else [])
    if not affected:
        return

    spacing = report["findings"][-1]
    details = spacing["details"]
    boxes = _highlight_boxes_by_page([spacing])[1]
    assert len(boxes) == len(affected)
    assert details["entry_index"] == str(affected[0])
    assert float(details["observed_line_pitch_points"]) == pytest.approx(pitches[affected[0]])
    assert tuple(boxes[0]) == tuple(map(float, details["bbox"].split(",")))
    for box, index in zip(boxes, affected, strict=True):
        first = 145 + index * 66
        last = first + pitches[index]
        assert first - 16 < box[1] < first < last < box[3] < last + 6
