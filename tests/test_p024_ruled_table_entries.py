"""Confirm omitted parts of list entries against a page-opening ruled table."""

import pymupdf
import pytest

from njit_auditor.pdf_layout import load_pdf_layout
from njit_auditor.pdf_title_case_highlights import attach_title_case_word_highlights
from njit_auditor.rules.pdf_toc_list_formatting import check_pdf_toc_list_formatting

_HEAD = "Measured model Outputs for Several"
_TAIL = "Across Repeated Trials in Several Different Sample Groups"
_TITLE = f"{_HEAD} regions {_TAIL}"


def _example(
    *, fragment: str = "regions", number: str = "2.1", title: str = _TITLE,
    folio: str = "17", duplicate: bool = False, ruled: bool = True, columns: bool = True,
    body_first: bool = True, split_number: bool = False,
) -> bytes:
    with pymupdf.open() as doc:
        page = doc.new_page(width=612, height=792)
        page.insert_text((215, 84), "LIST OF TABLES", fontname="tibo")
        page.insert_text((108, 150), "2.1")
        page.insert_text((140, 150), _HEAD)
        page.insert_text((370, 150), fragment)
        page.insert_text((150, 164), _TAIL + " .......... 17")
        for i in range(2, 6):
            page.insert_text((108, 150 + i * 25), f"2.{i} Other Model Results .... {16 + i}")
        for _ in range(2 if duplicate else 1):
            page = doc.new_page(width=612, height=792)
            if not body_first:
                page.insert_text((108, 75), "Earlier introductory paragraph.")
            start, end = title.split(" Across ", 1)
            label = f"Table {number}"
            if split_number:
                page.insert_text((108, 100), label, fontname="tibo", fontsize=12)
                page.insert_text((185, 100), start, fontsize=12)
            else:
                page.insert_text((108, 100), f"{label} {start}", fontsize=12)
            page.insert_text((108, 114), f"Across {end}.", fontsize=12)
            if ruled:
                for y in (120, 145, 170):
                    page.draw_line((140, y), (508, y))
            for y, left, right in [(136, "Group", "Count"), (163, "Control", "24")]:
                page.insert_text((150, y), left)
                if columns:
                    page.insert_text((380, y), right)
            page.insert_text((305, 754), folio, fontsize=12)
        return doc.tobytes()


@pytest.mark.parametrize("split_number", [False, True])
def test_full_title_restores_the_omitted_word_and_all_locations(split_number: bool) -> None:
    raw = _example(split_number=split_number)
    (finding,) = check_pdf_toc_list_formatting(load_pdf_layout(raw))
    assert finding.page == 1 and finding.rule_id == "P024"
    assert finding.details["title_case_context"] == _TITLE
    assert finding.details["title_case_corrected"] == _TITLE.replace(
        "model", "Model"
    ).replace("regions", "Regions").replace("Across", "across")
    attach_title_case_word_highlights(raw, [finding])
    boxes = finding.details["highlight_bboxes"].split(" | ")
    assert len(boxes) == 3
    assert float(boxes[0].split(",")[0]) < 300
    assert float(boxes[1].split(",")[0]) == 370
    assert float(boxes[2].split(",")[0]) == 150


@pytest.mark.parametrize("raw", [
    _example(fragment="annotation"), _example(title=_TITLE.replace("regions", "Regions")),
    _example(number="2.2"), _example(folio="18"), _example(duplicate=True),
    _example(ruled=False), _example(columns=False), _example(body_first=False),
])
def test_unverified_fragment_preserves_the_previous_diagnostic(raw: bytes) -> None:
    (finding,) = check_pdf_toc_list_formatting(load_pdf_layout(raw))
    assert finding.details["title_case_context"] == f"{_HEAD} {_TAIL}"
    assert "model" in finding.details["title_case_changes"]
    attach_title_case_word_highlights(raw, [finding])
    assert "highlight_bboxes" not in finding.details
