"""Publication histories are distinct from single-event preprint citations."""

import pymupdf as fitz
import pytest

from njit_auditor.pdf_layout import load_pdf_layout
from njit_auditor.rules.pdf_biosketch_publication_layout import (
    check_pdf_biosketch_publication_layout,
)
from njit_auditor.rules.pdf_citation_dates import repeated_publication_date

_LEAD = "G. Example. 2021. Measuring the speed of synthetic samples."
_DATE = "(Oct. 9, 2021). doi:10.9876/example"


@pytest.mark.parametrize("history", [
    "Working preprint. Manuscript under review at Example Reports.",
    "Preprint (v2). Article under peer review by Example Letters.",
    "Research preprint. Now under review with Example Transactions.",
])
def test_full_date_with_two_publication_events(history: str) -> None:
    assert repeated_publication_date([_LEAD, history, _DATE]) is None


@pytest.mark.parametrize("source", [
    "Working preprint.",
    "Preprint (v2).",
    "Preprint. Journal of Review Methods.",
    "Review of the Preprint Literature.",
    "Study of manuscripts under review. Example Preprint Library.",
])
def test_preprint_without_a_second_event_keeps_the_full_date(source: str) -> None:
    duplicate = repeated_publication_date([_LEAD, source, _DATE])
    assert duplicate is not None
    assert duplicate.fragments == ((2, "(Oct. 9, 2021)"),)


def test_sketch_classifies_each_history_independently() -> None:
    with fitz.open() as doc:
        page = doc.new_page(width=612, height=792)
        page.insert_text((215, 85), "BIOGRAPHICAL SKETCH", fontsize=14)
        page.insert_text((108, 190), "Presentations and Publications:", fontsize=12)
        for i, rows in enumerate([
            ["Working preprint.", _DATE],
            ["Working preprint. Article under", "review at Example Letters. " + _DATE],
            ["Journal of Example Methods 4, 2 (2021), 3-9."],
        ]):
            page.insert_text((108, 230 + i * 68), _LEAD)
            for j, row in enumerate(rows, 1):
                page.insert_text((144, 230 + i * 68 + j * 14), row)
        layout = load_pdf_layout(doc.tobytes())
        matches = [
            f for f in check_pdf_biosketch_publication_layout(layout)
            if f.details["issue_type"] == "biosketch_publication_date_repeated"
        ]
        assert [f.details["entry_index"] for f in matches] == ["0", "2"]
        assert "Oct. 9, 2021" in matches[0].details["suggested_fix"]
        assert "Keep 2021 after the authors" in matches[1].details["suggested_fix"]
