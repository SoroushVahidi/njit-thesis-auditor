"""Right-aligned labels can gain a digit without starting a new column."""

import pymupdf as fitz
import pytest

from njit_auditor.pdf_layout import load_pdf_layout
from njit_auditor.pdf_models import PdfDocument
from njit_auditor.rules.pdf_references_citations_structural import (
    _anchored_entries,
    _reference_rows,
    check_pdf_references_citations_structural,
)


def _layout(
    start: int = 7, *, kind: str = "[]", fault: str = "", ragged: bool = True,
) -> PdfDocument:
    with fitz.open() as doc:
        body = doc.new_page(width=612, height=792)
        body.insert_text((108, 92), "CHAPTER 1 INTRODUCTION", fontsize=14)
        for n in range(4):
            y = 129 + n * 128
            assert body.insert_textbox(
                (108, y, 540, y + 111),
                "The first instrument collects a sequence of experimental observations. "
                "These samples provide a simple comparison for the second instrument. " * 3,
                fontsize=12, fontname="tiro", align=fitz.TEXT_ALIGN_JUSTIFY,
            ) >= 0
        refs = doc.new_page(width=612, height=792)
        refs.insert_text((267, 85), "REFERENCES", fontsize=14)
        for i in range(4 if fault == "few" else 6):
            y = 125 + i * 84
            number = start + i + int(i >= 3 and fault == "missing")
            pair = "()" if fault == "mixed" and i == 4 else kind
            label = f"{pair[0]}{number}{pair[1]}"
            right = 132 + (4 if fault == "label" and i == 1 else 0)
            x = 145 + (5 if fault == "text" and i == 1 else 0)
            refs.insert_text((right - fitz.get_text_length(label, fontsize=12), y), label,
                             fontsize=12)
            first = "A. Sample. 2024. A Study of Noise Across Independent Test Stations."
            edge = 540 - (0, 29, 15, 31, 24, 20)[i] if ragged else 540
            origin = fitz.Point(x, y)
            scale = (edge - x) / fitz.get_text_length(first, fontsize=12)
            refs.insert_text(origin, first, fontsize=12, morph=(origin, fitz.Matrix(scale, 1)))
            continuation = "Journal of Synthetic Examples 8, 2, 1-8."
            if i == 1 and fault == "year":
                continuation = "2022. Journal of Synthetic Examples 8, 2, 1-8."
            refs.insert_text((145, y + 14), continuation, fontsize=12)
        return load_pdf_layout(doc.tobytes())


@pytest.mark.parametrize("start,kind", [(7, "[]"), (97, "[]"), (7, "()")])
def test_detached_label_digit_transition_preserves_alignment_review(
    start: int, kind: str,
) -> None:
    layout = _layout(start, kind=kind)
    entries, mode = _anchored_entries(_reference_rows(layout.pages[1], 2))
    assert mode == "sequential_numeric_labels"
    assert [len(entry) for entry in entries] == [2] * 6
    issue, = [
        f for f in check_pdf_references_citations_structural(layout)
        if f.details["issue_type"] == "references_justification_differs_from_body"
    ]
    assert issue.page == 2 and issue.details["affected_entry_count"] == "5"
    assert "hanging indents" in issue.details["suggested_fix"]


@pytest.mark.parametrize("fault", ["missing", "mixed", "label", "text", "few"])
def test_neither_digit_count_nor_one_shared_edge_proves_a_sequence(fault: str) -> None:
    layout = _layout(fault=fault)
    assert _anchored_entries(_reference_rows(layout.pages[1], 2)) == ([], "")


def test_consistent_right_margin_is_clear_across_label_width_change() -> None:
    layout = _layout(ragged=False)
    assert len(_anchored_entries(_reference_rows(layout.pages[1], 2))[0]) == 6
    assert not any(
        f.details["issue_type"] == "references_justification_differs_from_body"
        for f in check_pdf_references_citations_structural(layout)
    )


def test_indented_year_does_not_split_the_citation() -> None:
    layout = _layout(fault="year")
    entries, _ = _anchored_entries(_reference_rows(layout.pages[1], 2))
    assert [len(entry) for entry in entries] == [2] * 6
    assert entries[1][1].text.startswith("2022.")
