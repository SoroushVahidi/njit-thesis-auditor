"""Final punctuation of quoted Biographical Sketch publication entries."""

import pymupdf as fitz
import pytest

from njit_auditor.pdf_layout import load_pdf_layout
from njit_auditor.report_outputs import audit_findings_to_json_dict
from njit_auditor.report_view import build_report_view
from njit_auditor.rules.pdf_biosketch_publication_layout import (
    check_pdf_biosketch_publication_layout,
)

_ISSUE = "biosketch_publication_terminal_period_review"
_TITLE = 'J. Example, "Seasonal Rainfall."'
_END = "Journal of Synthetic Measurements, 2025"


def _document(
    title: str = _TITLE, end: str = _END, *, heading: str = "Publications",
    hanging: bool = True, spacing: int = 14, final: str = _END + ".",
) -> bytes:
    with fitz.open() as doc:
        p = doc.new_page(width=612, height=792)
        # The built-in single-byte encoding replaces curly quotes with middle dots.
        p.insert_font(fontname="EmbeddedTimes", fontbuffer=fitz.Font("tiro").buffer)
        p.insert_text((222, 100), "BIOGRAPHICAL SKETCH", fontsize=14)
        p.insert_text((108, 177), heading, fontsize=12)
        for y, author, venue in [(210, title, end), (280, _TITLE, final)]:
            p.insert_text((108, y), author, fontsize=11, fontname="EmbeddedTimes")
            p.insert_text((144 if hanging else 108, y + spacing), venue,
                          fontsize=11, fontname="EmbeddedTimes")
        return doc.tobytes()


@pytest.mark.parametrize("quotes", ['""', "“”", "””"])
def test_period_review_is_scoped_to_one_year_and_one_entry(quotes: str) -> None:
    data = _document(f"A. Example, {quotes[0]}Seasonal Rainfall.{quotes[1]}")
    with fitz.open(stream=data, filetype="pdf") as pdf:
        assert f"{quotes[0]}Seasonal Rainfall.{quotes[1]}" in pdf[0].get_text()
    findings = check_pdf_biosketch_publication_layout(load_pdf_layout(data))
    reviews = [f for f in findings if f.details["issue_type"] == _ISSUE]
    assert len(reviews) == 1
    finding = reviews[0]
    assert finding.rule_id == "P045" and finding.page == 1
    assert finding.details["triage_tier"] == "review"
    assert finding.details["entry_index"] == "0"
    assert all(s not in finding.model_dump_json() for s in ("Seasonal", "Example", "2025"))
    report = audit_findings_to_json_dict(reviews, {"audit_type": "pdf"})
    (card,) = build_report_view(report).findings
    assert card.has_highlight and card.bbox
    assert "period" in card.polished_comment and "citation style" in card.suggested_fix
    with fitz.open(stream=data, filetype="pdf") as pdf:
        rect = fitz.Rect(card.bbox)
        assert [w[4] for w in pdf[0].get_text("words")
                if (fitz.Rect(w[:4]).tl + fitz.Rect(w[:4]).br) / 2 in rect] == ["2025"]
        assert rect.y1 < 250


def test_same_year_on_multiple_rows_has_separate_targets_and_retains_spacing() -> None:
    data = _document(final=_END, spacing=23)
    findings = check_pdf_biosketch_publication_layout(load_pdf_layout(data))
    assert any(f.details["issue_type"] == "biosketch_publication_wrapped_line_spacing_not_single"
               for f in findings)
    reviews = [f for f in findings if f.details["issue_type"] == _ISSUE]
    assert [f.details["entry_index"] for f in reviews] == ["0", "1"]
    assert len({f.details["bbox"] for f in reviews}) == 2


@pytest.mark.parametrize("end", [
    _END + ".", _END + ")", _END + "a", _END + " revised", _END + " doi:10.1234/12345",
    "https://example.invalid/archive, 2025", "doi:10.1234/xyz, 2025",
    "Retrieved from archive, 2025", "Journal of Studies 2020, 2025", "Report, (2025)",
    "Issue 2025", "Journal of Research, 1234", "2025",
])
def test_exempt_endings_and_ambiguous_dates(end: str) -> None:
    findings = check_pdf_biosketch_publication_layout(load_pdf_layout(_document(end=end)))
    assert not any(f.details["issue_type"] == _ISSUE for f in findings)


@pytest.mark.parametrize("title", [
    'J. Example, "Seasonal Rainfall,"', 'J. Example, "Seasonal Rainfall"',
    'J. Example, "Unclosed Title.', "J. Example, Unquoted Title.",
    'The project was called "Seasonal Rainfall."', 'J. Example, "A." "B."',
])
def test_no_style_inferred_from_other_title_patterns(title: str) -> None:
    findings = check_pdf_biosketch_publication_layout(load_pdf_layout(_document(title)))
    assert not any(f.details["issue_type"] == _ISSUE for f in findings)


@pytest.mark.parametrize(("heading", "hanging"), [("Education", True), ("Publications", False)])
def test_requires_identifiable_publication_entries(heading: str, hanging: bool) -> None:
    data = _document(heading=heading, hanging=hanging)
    assert not any(f.details["issue_type"] == _ISSUE
                   for f in check_pdf_biosketch_publication_layout(load_pdf_layout(data)))


def test_omitted_separator_before_printed_year_uses_the_same_word() -> None:
    data = _document()
    doc = load_pdf_layout(data)
    row = next(line for block in doc.pages[0].text_blocks for line in block.lines
               if line.text == _END)
    row.text_with_separators = row.text
    row.text = row.text.replace(", ", ",")
    reviews = [f for f in check_pdf_biosketch_publication_layout(doc)
               if f.details["issue_type"] == _ISSUE]
    assert len(reviews) == 1
    with fitz.open(stream=data, filetype="pdf") as pdf:
        box = fitz.Rect(*map(float, reviews[0].details["bbox"].split(",")))
        assert [w[4] for w in pdf[0].get_text("words")
                if (fitz.Rect(w[:4]).tl + fitz.Rect(w[:4]).br) / 2 in box] == ["2025"]
