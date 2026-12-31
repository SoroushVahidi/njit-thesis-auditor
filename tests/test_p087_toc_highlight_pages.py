"""Route each repeated TOC heading to its own PDF page."""

from __future__ import annotations

from pathlib import Path

import pymupdf
import pytest

from njit_auditor.pdf_highlight import build_highlighted_pdf
from njit_auditor.pdf_layout import load_pdf_layout
from njit_auditor.report_outputs import audit_findings_to_json_dict
from njit_auditor.report_view import build_report_view
from njit_auditor.rules.pdf_toc_title_structure import check_pdf_toc_title_structure
from njit_auditor.web_app import _highlight_boxes_by_page

_ISSUE = "toc_generic_title_repeated"


@pytest.mark.parametrize(
    "baselines",
    [
        ((140, 190),),
        ((140,), (140,)),
        ((140, 190), (), (240, 290), (165, 215, 265, 315)),
    ],
)
def test_grouped_toc_card_keeps_targets_on_their_own_pages(
    baselines: tuple[tuple[int, ...], ...], tmp_path: Path,
) -> None:
    source = tmp_path / "toc.pdf"
    output = tmp_path / "highlights.pdf"
    with pymupdf.open() as doc:
        doc.new_page()
        for index, positions in enumerate(baselines):
            page = doc.new_page(width=612, height=792)
            heading = "TABLE OF CONTENTS" + (" (Continued)" if index else "")
            page.insert_text((200, 85), heading, fontsize=12, fontname="Times-Bold")
            for line, y in enumerate(range(140, 340, 25), 1):
                title = "Methods" if y in positions else f"Local study {index + 1}.{line}"
                row = f"{index + 1}.{line} {title} .... {10 * index + line}"
                page.insert_text((138, y), row, fontsize=10)
        doc.save(source)
    model = load_pdf_layout(source.read_bytes())

    findings = check_pdf_toc_title_structure(model)
    report = audit_findings_to_json_dict(findings, {"audit_type": "pdf"})
    (finding,) = report["findings"]
    details = finding["details"]
    assert details["issue_type"] == _ISSUE
    assert int(details["occurrence_count"]) == sum(map(len, baselines))
    expected = {i: rows for i, rows in enumerate(baselines, 2) if rows}
    assert details["occurrence_pages"] == ",".join(map(str, expected))
    by_page = _highlight_boxes_by_page([finding])
    assert by_page.keys() == expected.keys()
    for number, ys in expected.items():
        assert len(by_page[number]) == len(ys)
        for box, y in zip(by_page[number], ys, strict=True):
            assert y - 14 < box[1] < y < box[3] < y + 5

    (card,) = build_report_view(report).findings
    assert card.page == 2
    assert card.bbox is not None
    assert card.bbox[1] == by_page[2][0][1]
    assert card.bbox[3] == by_page[2][-1][3]
    assert tuple(map(float, details["union_bbox"].split(","))) == card.bbox

    result = build_highlighted_pdf(source, output, by_page)
    assert result.pages_highlighted == list(expected)
    assert result.skipped_count == 0
    with pymupdf.open(output) as highlighted:
        for page in highlighted:
            assert len(list(page.annots())) == len(expected.get(page.number + 1, ()))


@pytest.mark.parametrize(
    ("rule", "issue", "targets"),
    [
        ("P087", _ISSUE, "bad | 2:1,1,5,5 | 1:1,1,5,5 | 4:1,2"),
        ("P087", "toc_abstract_entry_present", "3:1,1,5,5"),
        ("P018", _ISSUE, "3:1,1,5,5"),
    ],
)
def test_invalid_or_unrelated_page_targets_do_not_change_the_primary_highlight(
    rule: str, issue: str, targets: str
) -> None:
    details = {"issue_type": issue, "bbox": "1,2,3,4", "continuation_page_bboxes": targets}
    finding = {"rule_id": rule, "page": 2, "details": details}
    assert _highlight_boxes_by_page([finding]) == {2: [(1.0, 2.0, 3.0, 4.0)]}
