"""Measure extra blank lines against single-spaced references on the same page."""

from __future__ import annotations

import pymupdf
import pytest

from njit_auditor.models import AuditFinding
from njit_auditor.pdf_layout import load_pdf_layout
from njit_auditor.report_outputs import audit_findings_to_json_dict
from njit_auditor.report_view import build_report_view
from njit_auditor.rules.pdf_references_citations_structural import (
    check_pdf_references_citations_structural,
)
from njit_auditor.web_app import _highlight_boxes_by_page

_WIDE = "references_inter_entry_spacing_too_wide"
_TIGHT = "references_inter_entry_spacing_too_tight"


def _references(
    steps: tuple[float, ...], *, size: float = 12, mutation: str = "", pages: int = 1,
) -> tuple[list[AuditFinding], list[float]]:
    pitch = size * 1.15
    with pymupdf.open() as doc:
        for _ in range(7 + pages):
            doc.new_page(width=612, height=792)
        doc[0].insert_text((108, 150), "CHAPTER 1")
        doc[6].insert_text((270, 90), "REFERENCES", fontname="Times-Bold", fontsize=size)
        number = 0
        for page_number in range(pages):
            page = doc[6 + page_number]
            y = 90 + 3 * pitch
            baselines = []
            for i, step in enumerate((*steps, 0)):
                number += 1
                label = number + int(mutation == "sequence" and i == 2)
                prefix = "" if mutation == "unnumbered" else f"[{label}] "
                page.insert_text(
                    (108, y), prefix + "A synthetic publication title,", fontsize=size,
                )
                baselines.append(y)
                y += pitch + int(mutation == "mixed" and i == 1)
                page.insert_text((138, y), "additional reference information.", fontsize=size)
                baselines.append(y)
                y += step * pitch
        model = load_pdf_layout(doc.tobytes())
    if mutation == "missing":
        for block in model.pages[6].text_blocks:
            for line in block.lines:
                if line.text.startswith("[2]"):
                    for span in line.spans:
                        span.size = None
    return check_pdf_references_citations_structural(model), baselines


@pytest.mark.parametrize("size", [10, 12, 14])
def test_exact_extra_lines_are_local_to_reference_pairs(size: float) -> None:
    findings, ys = _references((3, 2, 4, 2, 3), size=size)
    (wide,) = [f for f in findings if f.details["issue_type"] == _WIDE]
    assert wide.rule_id == "P064" and wide.page == 7
    assert wide.details["affected_gap_count"] == "3"
    assert wide.details["measured_inter_entry_gap_count"] == "5"
    assert wide.details["single_line_pitch_pt"] == f"{size * 1.15:.1f}"
    assert "synthetic" not in str(wide.details)
    report = audit_findings_to_json_dict([wide], {"audit_type": "pdf"})
    (card,) = build_report_view(report).findings
    assert card.has_highlight and card.page == 7
    assert "extra" in card.polished_comment.lower()
    assert "double spacing between" in card.suggested_fix.lower()
    assert not card.suggested_fix.endswith(("...", "…"))
    assert "single spacing within" in card.detailed_explanation.lower()
    assert "double spacing" in card.issue_type_explanation.lower()
    (item,) = report["findings"]
    boxes = _highlight_boxes_by_page([item])[7]
    assert [[j for j, y in enumerate(ys) if box[1] <= y <= box[3]] for box in boxes] == [
        [1, 2], [5, 6], [9, 10],
    ]


@pytest.mark.parametrize(
    ("steps", "mutation", "pages"),
    [
        ((2, 2, 2, 2, 2), "", 1),
        ((2.5, 2.5, 2.5, 2.5), "", 1),
        ((3, 3, 3, 3), "sequence", 1),
        ((3, 3, 3, 3), "unnumbered", 1),
        ((3, 3, 3, 3), "mixed", 1),
        ((3, 3, 3, 3, 3), "missing", 1),
        ((3, 2, 3, 2), "", 2),
    ],
)
def test_double_spacing_and_ambiguous_separators_are_preserved(
    steps: tuple[float, ...], mutation: str, pages: int,
) -> None:
    findings, _ = _references(steps, mutation=mutation, pages=pages)
    assert not any(f.details["issue_type"] == _WIDE for f in findings)


def test_tight_and_wide_separators_have_independent_evidence() -> None:
    findings, _ = _references((1, 3, 1, 3, 1, 3))
    assert {
        f.details["issue_type"]: f.details["affected_gap_count"]
        for f in findings if f.details["issue_type"] in {_TIGHT, _WIDE}
    } == {_TIGHT: "3", _WIDE: "3"}
