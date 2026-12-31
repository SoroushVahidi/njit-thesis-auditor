"""Full publication dates must stay distinct from retrieval and event dates."""

import pymupdf as fitz
import pytest

from njit_auditor.pdf_layout import load_pdf_layout
from njit_auditor.report_outputs import audit_findings_to_json_dict
from njit_auditor.report_view import build_report_view, report_view_to_dict
from njit_auditor.rules.pdf_biosketch_publication_layout import (
    check_pdf_biosketch_publication_layout,
)
from njit_auditor.rules.pdf_citation_dates import repeated_publication_date
from njit_auditor.rules.pdf_references_citations_structural import (
    check_pdf_references_citations_structural,
)

_LEAD = "[12] J. Example. 2024. Inspecting a set of synthetic samples."
_URL = "https://example.org/samples"


@pytest.mark.parametrize("publication,source", [
    ("Journal of Examples 9, 1", ", 12–18. doi: 10.9876/example"),
    ("Example Journal 8, 3, Article 17", ". doi: 10.9876/example"),
    ("Technical Report.", ". https://example.org/some- examples"),
    ("Technical Report.", ". https : / / www . example.org/long path / report.pdf"),
    ("Working preprint.", ". doi: 10.9876/sample. 1234."),
    ("Example Repository.", ". https://example.org/data/ examples"),
    ("Version 1.2.3.", f". {_URL}"),
    ("Working preprint, version 2.", "."),
    ("Working preprint.", ". doi: 10.9876/example"),
    ("Version 3.", ". arXiv: 2402.12345v3."),
    ("", f". Retrieved Mar. 12, 2024 from {_URL}"),
    ("", f". Retrieved March 1, 2025 from {_URL}"),
])
def test_publication_day_is_preserved(publication: str, source: str) -> None:
    match = repeated_publication_date([_LEAD, publication, "(Feb. 29, 2024)" + source])
    assert match is not None
    assert match.fragments == ((2, "(Feb. 29, 2024)"),)
    assert "Feb. 29, 2024" in match.correction()
    assert "access" in match.correction().lower()


@pytest.mark.parametrize("tail", [
    "Journal of Examples. (Oct. 12, 2024).",
    "Journal of Examples 9, 1 (Oct. 12, 2023), 1-15.",
    "Version 2. (April 31, 2024). https://example.org",
    "Version 2. (May 0, 2024). https://example.org",
    "Version 2. (May 33, 2024). https://example.org",
    "Version 2. (May 3, 2024).",
    "(May 3, 2024). https://example.org",
    "Version 2. (May 3, 2024). https://example.org Revised July 2024.",
    "Technical Report. (May 3, 2024). https://example.org. Revised.",
    "Technical Report. (May 3, 2024). https://example.org. Accessed May 4, 2024.",
    "Example Journal 4, accessed (Feb. 12, 2024). https://example.org",
    "Retrieved (Feb. 29, 2024). https://example.org",
    "Accessed. (Feb. 29, 2024). https://example.org",
    "Revised. (Feb. 29, 2024). https://example.org",
    "Published online. (Feb. 29, 2024). doi:10.9876/example",
    "Conference on Synthetic Examples. (Feb. 29, 2024). https://example.org",
    "In Proceedings of the Test Symposium 3, 4 (May 1, 2024), 9-11.",
    "https://example.org/(Feb. 29, 2024).",
    "https://example.org/version. (Feb. 29, 2024). https://example.org",
    "Edition 3. (May 1, 2024). https://example.org",
    "Version 3. Retrieved May 1, 2024 from https://example.org",
    "(Feb. 29, 2024). Retrieved Mar. 12, 2024 from a printed catalog.",
])
def test_day_without_publication_evidence_is_not_a_duplicate(tail: str) -> None:
    assert repeated_publication_date([_LEAD, tail]) is None


def test_day_requires_matching_author_year_and_valid_calendar_date() -> None:
    tail = f"Technical Report. (Feb. 29, 2023). {_URL}"
    assert repeated_publication_date([_LEAD.replace("2024", "2023"), tail]) is None
    once = _LEAD.replace(" 2024.", "")
    assert repeated_publication_date([once, f"Technical Report. (Feb. 29, 2024). {_URL}"]) is None
    assert repeated_publication_date([once, f"Technical Report. (Feb. 28, 2023). {_URL}"]) is None


def test_split_date_highlights_and_web_action_exclude_access_date() -> None:
    with fitz.open() as doc:
        doc.new_page().insert_text((108, 90), "CHAPTER 1 INTRODUCTION")
        refs = doc.new_page()
        refs.insert_text((253, 85), "REFERENCES", fontsize=14)
        for index, (left, text) in enumerate([
            (108, _LEAD.replace("[12]", "[123]")),
            (144, "Technical Report. (September 12,"),
            (144, "2024). Retrieved September 23, 2024 from https://example.org"),
            (108, "[124] J. Example. September 12, 2024. A corrected report."),
            (144, "Retrieved September 23, 2024 from https://example.org"),
        ]):
            refs.insert_text((left, 130 + index * 20), text)
        layout = load_pdf_layout(doc.tobytes())
        finding, = [
            f for f in check_pdf_references_citations_structural(layout)
            if f.details["issue_type"] == "references_publication_date_repeated"
        ]
        assert finding.page == 2
        boxes = finding.details["highlight_bboxes"].split(" | ")
        rects = [fitz.Rect(*map(float, b.split(","))) for b in boxes]
        for box, fragment in zip(rects, ["(September 12,", "2024)"], strict=True):
            target, = refs.search_for(fragment)
            assert all(abs(a - b) < 0.1 for a, b in zip(box, target, strict=True))
        report = audit_findings_to_json_dict([finding], {"audit_type": "pdf"})
        card, = report_view_to_dict(build_report_view(report))["findings"]
        action = finding.details["suggested_fix"]
        assert "reference 123," in action and "September 12, 2024" in action
        assert "23" not in action.split(",", 1)[1]
        assert card["suggested_fix"] == action
        assert report["findings"][0]["student_visible_problem"]


def test_sketch_retains_preprint_date_and_ignores_single_publication_date() -> None:
    with fitz.open() as doc:
        page = doc.new_page(width=612, height=792)
        page.insert_text((215, 85), "BIOGRAPHICAL SKETCH", fontsize=14)
        page.insert_text((108, 190), "Presentations and Publications:", fontsize=12)
        for i, year in enumerate(["2024. ", "", "2023. "]):
            page.insert_text((108, 230 + i * 44), f"J. Example. {year}A Sample Study of Rain.")
            page.insert_text((144, 244 + i * 44), "Test preprint. (May 2, 2024). doi:10.9876/rain")
        layout = load_pdf_layout(doc.tobytes())
        issue, = [
            f for f in check_pdf_biosketch_publication_layout(layout)
            if f.details["issue_type"] == "biosketch_publication_date_repeated"
        ]
        assert issue.rule_id == "P045" and issue.details["entry_index"] == "0"
        assert "May 2, 2024" in issue.details["suggested_fix"]
        target = fitz.Rect(*map(float, issue.details["bbox"].split(",")))
        assert target.y0 < 244 < target.y1


@pytest.mark.parametrize("detached", [False, True])
def test_separate_space_runs_preserve_title_and_full_date(detached: bool) -> None:
    with fitz.open() as doc:
        doc.new_page().insert_text((108, 90), "CHAPTER 1 INTRODUCTION")
        refs = doc.new_page()
        refs.insert_text((253, 85), "REFERENCES", fontsize=14)
        if detached:
            refs.insert_text((108, 130), "[12]")
        refs.insert_text((145, 130), _LEAD.removeprefix("[12] ") if detached else _LEAD)
        refs.insert_text((145, 150), f"Technical Report. (May 2, 2024). {_URL}")
        refs.insert_text((108, 180), _LEAD.replace("[12]", "[13]"))
        refs.insert_text((145, 200), f"Technical Report. Accessed. (May 3, 2024). {_URL}")
        layout = load_pdf_layout(doc.tobytes())
        for block in layout.pages[1].text_blocks:
            for line in block.lines:
                if " " in line.text:
                    line.text_with_separators = line.text
                    line.text = line.text.replace(" ", "")
        before = layout.model_dump()
        finding, = [
            f for f in check_pdf_references_citations_structural(layout)
            if f.details["issue_type"] == "references_publication_date_repeated"
        ]
        assert "reference 12," in finding.details["suggested_fix"]
        assert "May 2, 2024" in finding.details["suggested_fix"]
        assert finding.details["highlight_bboxes"]
        assert layout.model_dump() == before
