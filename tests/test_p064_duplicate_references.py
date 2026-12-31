"""Review matching numbered citations without exposing their text or identifiers."""

import json
from typing import TypedDict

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

_ISSUE = "references_possible_duplicate_entry"
_BODY = "Synthetic study of placeholder colors. Example Journal, 2020."
_FIELD = "doi: 10.0000/(TEST)2020-"
_LINK = "451. URL https://example.invalid/(TEST)2020-451."


def _check(
    *,
    glued: bool = False,
    body: str = _BODY,
    field: str = _FIELD,
    link: str = _LINK,
    label: str | None = None,
    count: int = 6,
    heading: str = "REFERENCES",
    third_copy: bool = False,
    marker_format: str = "[{}]",
    target: int = 4,
    separate_pages: bool = False,
) -> list[AuditFinding]:
    with pymupdf.open() as doc:
        for _ in range(8):
            doc.new_page(width=612, height=792)
        doc[0].insert_text((108, 150), "CHAPTER 1")
        page = doc[6]
        page.insert_text((270, 90), heading, fontsize=12)
        for i in range(1, count + 1):
            y = 132 + 56 * ((i - 1) % (count // 2) if separate_pages else i - 1)
            if separate_pages and i == count // 2 + 1:
                page = doc[7]
            marker = label if i == target and label is not None else marker_format.format(i)
            if i == target:
                rows = (body, field, link)
            elif i == 2 or (third_copy and i == 5):
                rows = (_BODY, _FIELD, _LINK)
            else:
                rows = (f"Independent study number {i}.", _FIELD, _LINK)
            page.insert_text((108, y), marker + ("" if glued else " ") + rows[0], fontsize=12)
            for offset, text in enumerate(rows[1:], 1):
                page.insert_text((138, y + 14 * offset), text, fontsize=12)
        layout = load_pdf_layout(doc.tobytes())
    return [
        f for f in check_pdf_references_citations_structural(layout)
        if f.details["issue_type"] == _ISSUE
    ]


@pytest.mark.parametrize("glued", [False, True])
def test_later_entry_has_private_review_card_and_exact_highlight(glued: bool) -> None:
    (finding,) = _check(glued=glued, link=_LINK.replace("(TEST)", "%28TEST%29"))
    assert finding.rule_id == "P064"
    report = audit_findings_to_json_dict([finding], {"audit_type": "pdf"})
    (item,) = report["findings"]
    (card,) = build_report_view(report).findings
    assert card.has_highlight and card.page == 7
    assert "2 and 4" in card.suggested_fix and "confirm" in card.suggested_fix.lower()
    assert "citations" in card.suggested_fix and not card.suggested_fix.endswith(("...", "…"))
    assert all(s not in json.dumps(report) for s in ("placeholder", "10.0000", "TEST", "invalid"))
    boxes = _highlight_boxes_by_page([item])
    assert set(boxes) == {7}
    (box,) = boxes[7]
    assert 272 < box[1] < 300 and 328 < box[3] < 356


def test_subsequent_duplicates_point_to_the_first_number() -> None:
    first, second = _check(third_copy=True)
    assert "2 and 4" in first.details["suggested_fix"]
    assert "2 and 5" in second.details["suggested_fix"]
    assert first.details["bbox"] != second.details["bbox"]


@pytest.mark.parametrize("style", ["({})", "{}."])
def test_agreeing_doi_can_wrap_differently_and_omit_the_url(style: str) -> None:
    (finding,) = _check(marker_format=style, field="DOI: 10.0000/", link="(TEST)2020-451.")
    assert "2 and 4" in finding.details["suggested_fix"]


def test_comparison_does_not_cross_page_boundaries() -> None:
    assert not _check(count=12, separate_pages=True, target=8)


class _Change(TypedDict, total=False):
    body: str
    field: str
    link: str
    label: str
    heading: str


@pytest.mark.parametrize("change", [
    {"body": "A different article. Example Journal, 2020."},
    {"body": "Erratum. " + _BODY},
    {"field": "doi: 10.0000/(TEST)2021-"},
    {"link": "452."},
    {"field": "Available from the publisher."},
    {"field": "doi: 10.0000/(TEST)2020-", "link": "451. doi: 10.0000/other."},
    {"label": "[2]"},
    {"label": "[7]"},
    {"label": "(4)"},
    {"label": ""},
    {"heading": "EXAMPLES"},
])
def test_unconfirmed_entry_pairs_stay_clear(change: _Change) -> None:
    assert not _check(**change)


def test_small_group_does_not_establish_page_anchors() -> None:
    assert not _check(count=4)
