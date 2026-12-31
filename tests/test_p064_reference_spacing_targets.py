"""Keep highlights local to measured row pairs in reference spacing checks."""

from __future__ import annotations

from pathlib import Path

import pymupdf
import pytest

from njit_auditor.models import AuditFinding
from njit_auditor.pdf_layout import load_pdf_layout
from njit_auditor.report_outputs import audit_findings_to_json_dict
from njit_auditor.report_text import write_text_report
from njit_auditor.report_view import build_report_view
from njit_auditor.rules.pdf_references_citations_structural import (
    check_pdf_references_citations_structural,
)
from njit_auditor.web_app import _highlight_boxes_by_page

_WITHIN = "references_entry_not_single_spaced"
_BETWEEN = "references_inter_entry_spacing_too_tight"


def _spacing(
    large: tuple[int, ...], tight: tuple[int, ...], *, detach: bool = False
) -> tuple[list[AuditFinding], list[int]]:
    with pymupdf.open() as doc:
        for _ in range(8):
            doc.new_page(width=612, height=792)
        doc[0].insert_text((108, 150), "CHAPTER 1")
        page = doc[6]
        page.insert_text((270, 90), "REFERENCES", fontname="Times-Bold", fontsize=12)
        y = 132
        baselines = []
        for i in range(6):
            label = f"[{i + 1}]"
            if detach:
                page.insert_text((108, y), label, fontsize=12)
            page.insert_text(
                (138 if detach else 108, y),
                ("" if detach else label + " ") + "Synthetic citation with an example title,",
                fontsize=12,
            )
            baselines.append(y)
            for j in range(2):
                y += 24 if 2 * i + j in large else 14
                page.insert_text((138, y), "additional publication information.", fontsize=12)
                baselines.append(y)
            y += 14 if i in tight else 28
        model = load_pdf_layout(doc.tobytes())
    findings = check_pdf_references_citations_structural(model)
    return [f for f in findings if f.details["issue_type"] in {_WITHIN, _BETWEEN}], baselines


@pytest.mark.parametrize("detach", [False, True])
def test_internal_and_between_entry_highlights_stay_separate(detach: bool) -> None:
    findings, ys = _spacing((0, 1, 7), (0, 2, 4), detach=detach)
    report = audit_findings_to_json_dict(findings, {"audit_type": "pdf"})
    cards = build_report_view(report).findings
    assert len(cards) == len(findings) == 2
    assert all(c.has_highlight and c.page == 7 for c in cards)
    expected = {
        _WITHIN: [(0, 2), (10, 11)],
        _BETWEEN: [(2, 3), (8, 9), (14, 15)],
    }
    for item in report["findings"]:
        details = item["details"]
        assert details["affected_gap_count"] == "3"
        by_page = _highlight_boxes_by_page([item])
        assert set(by_page) == {7}
        boxes = by_page[7]
        assert tuple(map(float, details["bbox"].split(","))) == tuple(boxes[0])
        for box, (first, last) in zip(boxes, expected[details["issue_type"]], strict=True):
            assert [i for i, y in enumerate(ys) if box[1] <= y <= box[3]] == list(
                range(first, last + 1)
            )


@pytest.mark.parametrize(
    ("large", "tight", "expected"),
    [
        ((), (), []),
        ((0,), (0, 1), []),
        ((0, 3), (0, 1), [_WITHIN]),
        ((0,), (0, 1, 2), [_BETWEEN]),
    ],
)
def test_spacing_evidence_counts_stay_unchanged(
    large: tuple[int, ...], tight: tuple[int, ...], expected: list[str],
) -> None:
    findings, _ = _spacing(large, tight)
    assert [f.details["issue_type"] for f in findings] == expected


@pytest.mark.parametrize(
    ("large", "tight", "issue"),
    [((0, 1), (), _WITHIN), ((), (0, 1, 2), _BETWEEN)],
)
def test_reference_spacing_advice_survives_report_exports(
    tmp_path: Path, large: tuple[int, ...], tight: tuple[int, ...], issue: str,
) -> None:
    findings, _ = _spacing(large, tight)
    (finding,) = findings
    assert finding.details["issue_type"] == issue
    advice = finding.details["suggested_fix"]
    assert "single spacing within" in advice and "double spacing between" in advice
    assert "advisor" in advice and "style" in advice
    metadata = {"audit_type": "pdf", "input_file_name": "references.pdf"}
    report = audit_findings_to_json_dict(findings, metadata)
    (item,) = report["findings"]
    assert item["details"]["suggested_fix"] == advice
    (card,) = build_report_view(report).findings
    assert card.has_highlight and card.suggested_fix.rstrip(".") == advice.rstrip(".")
    assert not card.suggested_fix.endswith(("...", "…"))
    path = tmp_path / "comments.txt"
    write_text_report(findings, metadata, path)
    assert advice.rstrip(".") in " ".join(path.read_text(encoding="utf-8").split())
