"""Bare continuation labels need their own title review, independent of list checks."""

from __future__ import annotations

import pymupdf as fitz
import pytest

from njit_auditor.pdf_layout import load_pdf_layout
from njit_auditor.polished_comments import build_polished_comment
from njit_auditor.report_outputs import audit_findings_to_json_dict
from njit_auditor.report_view import build_report_view
from njit_auditor.rules.pdf_captions import check_pdf_captions

_ISSUE = "continued_table_title_review"


def _table(page: fitz.Page, number: str, variant: str) -> None:
    marker = "Table " + number
    title = "Seasonal Rainfall Trends"
    if variant in {"initial", "no_title"}:
        page.insert_text((72, 86), marker, fontname="tibo")
        if variant == "initial":
            end = 72 + fitz.get_text_length(marker, fontname="tibo", fontsize=11)
            page.insert_text((end, 86), ". " + title, fontname="tiro")
    else:
        suffix = {
            "parentheses": "(Continued)",
            "correct": "(Continued) " + title,
            "inline": "Continued " + title,
            "prose": "continued to show several trends.",
        }.get(variant, "Continued")
        if variant == "different_number":
            marker = "Table 7.3"
        page.insert_text((77, 86), f"{marker}. {suffix}",
                         fontname="tiro" if variant == "regular" else "tibo")
        if variant == "separate":
            page.insert_text((226, 86), title, fontname="tiro")
    top = 94
    if variant == "wrapped":
        page.insert_text((72, 102), title, fontname="tiro")
        top = 110
    left = 100 if variant == "shift" else 72
    if variant != "no_border":
        page.draw_line((left, top), (520, top))
        page.draw_line((left, top + 20), (520, top + 20))
    if variant == "split_cell":
        page.insert_text((80, top + 14), "Sample", fontname="tibo")
        page.insert_text((132, top + 14), "Site", fontname="tibo")
    else:
        page.insert_text((80, top + 14), "Sample Site", fontname="tibo")
    if variant != "no_columns":
        value = "Temperature" if variant == "other_header" else "Rainfall"
        page.insert_text((300, top + 14), value, fontname="tibo")
    if variant != "empty":
        y = top + (120 if variant == "distant" else 36)
        page.insert_text((80, y), "West")
        page.insert_text((300, y), "45")


def _fixture(*variants: str, number: str = "B.2", portrait: bool = False) -> bytes:
    with fitz.open() as pdf:
        for variant in variants:
            page = pdf.new_page(width=612 if portrait else 792, height=792 if portrait else 612)
            if variant != "gap":
                _table(page, number, variant)
        return pdf.tobytes()


@pytest.mark.parametrize(("number", "portrait"), [("B.2", False), ("4.1", True)])
def test_continuation_word_is_local_and_each_page_is_reviewable(
    number: str, portrait: bool,
) -> None:
    data = _fixture("initial", "bare", "split_cell", number=number, portrait=portrait)
    findings = [f for f in check_pdf_captions(load_pdf_layout(data))
                if f.details.get("issue_type") == _ISSUE]
    assert [(f.rule_id, f.page) for f in findings] == [("P017", 2), ("P017", 3)]
    with fitz.open(stream=data, filetype="pdf") as pdf:
        for index, finding in enumerate(findings, 1):
            box = fitz.Rect(*map(float, finding.details["bbox"].split(",")))
            assert [w[4] for w in pdf[index].get_text("words")
                    if (fitz.Rect(w[:4]).tl + fitz.Rect(w[:4]).br) / 2 in box] == ["Continued"]
            assert finding.details["triage_tier"] == "review"
            assert finding.details["initial_page"] == "1"
            assert "Seasonal" not in finding.model_dump_json()
            fix = finding.details["suggested_fix"]
            assert "(Continued)" in fix and "title" in fix
            comment = build_polished_comment(rule_id="P017", details=finding.details)
            assert "(Continued)" in comment and "title" in comment
    report = audit_findings_to_json_dict(findings, {"audit_type": "pdf"})
    view = build_report_view(report)
    assert [card.page for card in view.findings if card.has_highlight] == [2, 3]
    assert len(view.grouped_problems) == 1
    for card in view.findings:
        assert "(Continued)" in card.suggested_fix
        assert "original table title" in card.suggested_fix
        assert "..." not in card.suggested_fix


@pytest.mark.parametrize("variant", [
    "parentheses", "correct", "inline", "separate", "wrapped", "prose", "regular",
    "different_number", "other_header", "no_columns", "empty", "no_border", "shift", "gap",
    "distant",
])
def test_uncorroborated_or_already_titled_pages_do_not_start_a_chain(variant: str) -> None:
    data = _fixture("initial", variant, "bare")
    assert not any(f.details.get("issue_type") == _ISSUE
                   for f in check_pdf_captions(load_pdf_layout(data)))


@pytest.mark.parametrize("first", ["no_title", "bare", "gap"])
def test_no_original_title(first: str) -> None:
    doc = load_pdf_layout(_fixture(first, "bare"))
    assert not any(f.details.get("issue_type") == _ISSUE for f in check_pdf_captions(doc))


def test_nonconsecutive_subset_cannot_supply_an_original() -> None:
    doc = load_pdf_layout(_fixture("initial", "bare", "bare"))
    doc.pages.pop(1)
    assert not any(f.details.get("issue_type") == _ISSUE for f in check_pdf_captions(doc))


def test_renumbering_a_subset_does_not_restore_physical_adjacency() -> None:
    doc = load_pdf_layout(_fixture("initial", "bare", "bare"))
    doc.pages.pop(1)
    doc.pages[-1].page_number = 2
    assert not any(f.details.get("issue_type") == _ISSUE for f in check_pdf_captions(doc))


def test_new_title_restarts_the_page_chain() -> None:
    doc = load_pdf_layout(_fixture("initial", "bare", "initial", "bare"))
    reviews = [f for f in check_pdf_captions(doc) if f.details.get("issue_type") == _ISSUE]
    assert [(f.page, f.details["initial_page"]) for f in reviews] == [(2, "1"), (4, "3")]
