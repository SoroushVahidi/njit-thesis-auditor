"""Sentence-case entries retain an uppercase initial after a subtitle colon."""

from pathlib import Path

import pymupdf
import pytest

from njit_auditor.pdf_layout import load_pdf_layout
from njit_auditor.pdf_title_case_highlights import attach_title_case_word_highlights
from njit_auditor.report_outputs import audit_findings_to_json_dict
from njit_auditor.report_view import build_report_view
from njit_auditor.rules.pdf_toc_list_formatting import check_pdf_toc_list_formatting


def _document(path: Path, title: str) -> None:
    with pymupdf.open() as doc:
        for heading, prefix in [("TABLE OF CONTENTS", "1.2."), ("LIST OF FIGURES", "1.")]:
            page = doc.new_page(width=612, height=792)
            page.insert_text((210, 85), heading, fontname="Times-Bold", fontsize=14)
            for index, text in enumerate(["Existing methods for measurements", title,
                                          "Further studies of temperature"], 1):
                page.insert_text((108, 100 + index * 27), f"{prefix}{index}  {text}", fontsize=11)
                page.insert_text((505, 100 + index * 27), f"{index + 10}", fontsize=11)
        doc.save(path)


@pytest.mark.parametrize("initial", ["the", "changes", "an"])
def test_only_subtitle_initial_changes(tmp_path: Path, initial: str) -> None:
    path = tmp_path / "list.pdf"
    _document(path, f"Water measurements: {initial} effect of solar heating")
    findings = check_pdf_toc_list_formatting(load_pdf_layout(str(path)))
    assert [(f.page, f.details["source_q_rule_id"]) for f in findings] == [(1, "Q051"), (2, "Q074")]
    attach_title_case_word_highlights(str(path), findings)
    for finding in findings:
        assert finding.details["flagged_word"] == initial
        assert finding.details["corrected_word"] == initial.capitalize()
        assert "title_case_corrected" not in finding.details
        assert " | " not in finding.details["highlight_bboxes"]
    view = build_report_view(audit_findings_to_json_dict(findings, {"audit_type": "pdf"}))
    assert len(view.findings) == 2
    for card in view.findings:
        assert "colon" in card.suggested_fix.lower()
        assert "title case" not in card.polished_comment.lower()
        assert card.bbox and card.bbox[0] > 150


@pytest.mark.parametrize("term", [
    "The", "3 of", "# of", "mRNA", "DNA", "p = 0.5", "x", "e.g.", "low-dose",
])
def test_symbols_names_notation_and_capitals_are_protected(tmp_path: Path, term: str) -> None:
    path = tmp_path / "controls.pdf"
    _document(path, f"Water measurements: {term} levels in the test")
    assert not check_pdf_toc_list_formatting(load_pdf_layout(str(path)))


def test_both_subtitle_targets_share_a_single_finding_per_entry(tmp_path: Path) -> None:
    path = tmp_path / "two.pdf"
    _document(path, "Water levels: part one: results of the survey")
    findings = check_pdf_toc_list_formatting(load_pdf_layout(str(path)))
    attach_title_case_word_highlights(str(path), findings)
    assert len(findings) == 2
    assert all(len(f.details["highlight_bboxes"].split(" | ")) == 2 for f in findings)


@pytest.mark.parametrize("extra", [True, False])
def test_skipped_right_hand_phrase_cannot_create_a_colon_target(extra: bool) -> None:
    from njit_auditor.pdf_models import BBox, PdfPage, PdfTextBlock, PdfTextLine
    from njit_auditor.rules.pdf_toc_alignment import TocPageContext
    from njit_auditor.rules.pdf_toc_list_formatting import _sentence_case_colon

    def part(text: str, x: int, y: int) -> PdfTextLine:
        return PdfTextLine(text=text, bbox=BBox(x0=x, y0=y, x1=x + 110, y1=y + 12))

    lines = [part("1.2 Field research:", 110, 150), part("measurements from each site", 140, 164)]
    if extra:
        lines.insert(1, part("Preliminary", 360, 150))
    bounds = BBox(x0=110, y0=150, x1=540, y1=176)
    page = PdfPage(page_number=1, width=612, height=792, text_blocks=[
        PdfTextBlock(text="", bbox=bounds, lines=lines),
    ])
    context = TocPageContext(page, "list_of_figures", 90)
    result = _sentence_case_colon(context, 1, "Field research: measurements from each site", bounds)
    assert (result is None) == extra
