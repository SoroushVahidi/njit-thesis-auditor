"""Synthetic author-year, publisher and unnumbered journal date controls."""

import pymupdf as fitz
import pytest

from njit_auditor.pdf_layout import load_pdf_layout
from njit_auditor.rules.pdf_citation_dates import repeated_publication_date
from njit_auditor.rules.pdf_references_citations_structural import (
    check_pdf_references_citations_structural,
)

_AUTHOR_TITLE = "A. Sample. 2020. A comparison of synthetic instruments."
_EVENT = "In Proceedings of the Test Conference."
_PUBLISHER = "Example Press, Test City, USA,"


@pytest.mark.parametrize("author_title,venue,tail", [
    (_AUTHOR_TITLE, _EVENT, f"{_PUBLISHER} (March 2020), 9–17."),
    ("A. Sample et al. 2020. Testing a new instrument.", _EVENT,
     "Test Association, Online, (March 2020), 1-4."),
    (_AUTHOR_TITLE, "Transactions on Example Methods", "(March 2020). https://example.org/abc"),
    (_AUTHOR_TITLE, "Journal of Synthetic Studies", "(March 2020). doi:10.9999/example"),
])
def test_venue_month_and_year_after_author_year(
    author_title: str, venue: str, tail: str,
) -> None:
    match = repeated_publication_date([author_title, venue, tail])
    assert match is not None
    assert match.fragments == ((2, "(March 2020)"),)
    assert "March before 2020" in match.correction()


@pytest.mark.parametrize("venue", [
    f"{_EVENT} {_PUBLISHER} (March 2021), 9-17.",
    f"{_EVENT} {_PUBLISHER} (2020), 9-17.",
    f"{_EVENT} {_PUBLISHER} (March 2020).",
    f"{_EVENT} Retrieved from Example Press, Test City, (March 2020), 9-17.",
    "In Proceedings of the Test Conference, Test City, (March 2020), 9-17.",
    "Proceedings of the Test Conference (March 2020), 9-17.",
    "Transactions on Example Methods (March 2020).",
    "Journal of Synthetic Studies accessed (March 2020). https://example.org",
    "Journal of Synthetic Studies (March 2019). https://example.org",
    "Journal of Synthetic Studies (March 2020). Revised April 2020.",
    "Journal of Synthetic Studies (March 2020). https://example.org Revised April 2020.",
    "Journal of Synthetic Studies. https://example.org/(March 2020).",
])
def test_venue_date_needs_publication_context(venue: str) -> None:
    assert repeated_publication_date([_AUTHOR_TITLE, venue]) is None


def test_wrapped_numeric_line_preserves_reference_label_and_date_fragments() -> None:
    with fitz.open() as doc:
        body = doc.new_page()
        body.insert_text((108, 90), "CHAPTER 1 INTRODUCTION")
        refs = doc.new_page()
        refs.insert_text((253, 85), "REFERENCES", fontsize=14)
        for index, (left, text) in enumerate([
            (108, "[1] " + _AUTHOR_TITLE),
            (145, "In Proceedings of the Test Conference"),
            (145, "2019. Example Press, Test City, (Mar."),
            (145, "2020), 4-8."),
            (108, "[2] " + _AUTHOR_TITLE),
            (145, "Journal of Test Systems 4, 3 (2020), 8-10."),
            (108, "[3] " + _AUTHOR_TITLE),
            (145, "Journal of Other Systems 5, 2 (2021), 8-10."),
        ]):
            refs.insert_text((left, 130 + index * 20), text)
        layout = load_pdf_layout(doc.tobytes())
        findings = [
            f for f in check_pdf_references_citations_structural(layout)
            if f.details["issue_type"] == "references_publication_date_repeated"
        ]
        assert len(findings) == 2
        assert "reference 1," in findings[0].details["suggested_fix"]
        assert "Mar. before 2020" in findings[0].details["suggested_fix"]
        assert len(findings[0].details["highlight_bboxes"].split(" | ")) == 2
        assert "reference 2," in findings[1].details["suggested_fix"]
        assert findings[1].details["entry_index"] == "1"
