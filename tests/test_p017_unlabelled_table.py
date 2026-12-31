"""A data grid embedded in prose between two corroborated listed tables."""

import pymupdf
import pytest

from njit_auditor.pdf_layout import load_pdf_layout
from njit_auditor.pdf_models import BBox, PdfDocument, PdfGraphicBlock
from njit_auditor.report_outputs import audit_findings_to_json_dict
from njit_auditor.report_view import build_report_view
from njit_auditor.rules.pdf_captions import check_pdf_captions


def _sample(change: str = "") -> PdfDocument:
    with pymupdf.open() as pdf:
        listing = pdf.new_page()
        listing.insert_text((108, 88), "LIST OF TABLES")
        listing.insert_text((108, 134), "3.2  Field Observations ...................... 11")
        if change == "already listed":
            listing.insert_text((108, 158), "3.3  Station Records ...................... 12")
        number = "4.1" if change == "new chapter" else "3.4"
        listing.insert_text((108, 182), f"{number}  Later Observations ...................... 13")
        for folio in (11, 12, 13):
            page = pdf.new_page()
            if change != "no folio" or folio != 12:
                printed = 15 if change == "offset" and folio == 12 else folio
                page.insert_text((291, 800), str(printed))
            if folio != 12:
                if folio == 11:
                    title = "Table 3.2 Field Observations"
                else:
                    title = f"Table {number} Later Observations"
                if change != "no second anchor" or folio == 11:
                    page.insert_text((108, 88), title, fontname="hebo")
                continue

            if change == "unrelated figure":
                page.insert_text((108, 88), "Figure 3.7 Readings from a different site")
            if change != "page opening":
                page.insert_text((108, 151), "The sample covered the entire region.")
            if change in {"label", "continued", "figure", "bare label"}:
                title = {
                    "label": "Table 3.3 Station Records",
                    "continued": "Table 3.2 (Continued)",
                    "figure": "Figure 3.3 Station records.",
                    "bare label": "Table",
                }[change]
                page.insert_text((108, 172), title)
            if change != "no grid":
                page.draw_rect((120, 190, 480, 280))
                for x in (260, 370):
                    page.draw_line((x, 190), (x, 280))
                page.draw_line((120, 220), (480, 220))
            font = "helv" if change == "plain heading" else "hebo"
            page.insert_text((270, 210), "Low", fontname=font)
            page.insert_text((380, 210), "High", fontname=font)
            for y, site, low, high in [(240, "Forest", "12", "45"), (265, "Hill", "23", "62")]:
                if change == "one row" and y == 265:
                    continue
                page.insert_text((130, y), site)
                for left, title, value in [(270, "Low", low), (380, "High", high)]:
                    cell_x = float(left)
                    if change == "right aligned":
                        cell_x += pymupdf.get_text_length(title, fontname=font)
                        cell_x -= pymupdf.get_text_length(value)
                    if change == "shift":
                        cell_x += 20
                    if change == "layout" and left == 380:
                        value = "N/A"
                    page.insert_text((cell_x, y), value)
            if change == "below":
                page.insert_text((108, 295), "Figure 3.3 Station records.")
            if change != "at end":
                page.insert_text((108, 306), "We repeated the survey the next year.")
        return load_pdf_layout(pdf.tobytes())


def _warnings(change: str) -> list[dict[str, str]]:
    return [
        f.details for f in check_pdf_captions(_sample(change))
        if f.rule_id == "P017" and f.page == 3
        and f.details["issue_type"] == "table_numbered_title_review"
    ]


@pytest.mark.parametrize("change", ["", "unrelated figure", "right aligned"])
def test_embedded_grid_review_uses_grid_and_does_not_guess_number(change: str) -> None:
    finding, = _warnings(change)
    assert list(map(float, finding["bbox"].split(","))) == pytest.approx([120, 190, 480, 280])
    assert "List of Tables" in finding["suggested_fix"]
    assert "numbered title" in finding["suggested_fix"]
    assert "3." not in str(finding)
    assert "Forest" not in str(finding)


@pytest.mark.parametrize("change", [
    "already listed", "new chapter", "no folio", "no second anchor", "page opening",
    "label", "continued", "figure", "bare label", "no grid", "plain heading",
    "one row", "layout", "at end", "below", "shift", "offset",
])
def test_ambiguous_or_labelled_grid_stays_clear(change: str) -> None:
    assert not _warnings(change)


def test_graphic_overlapping_the_grid_is_ambiguous() -> None:
    document = _sample()
    document.pages[2].graphic_blocks.append(
        PdfGraphicBlock(bbox=BBox(x0=110, y0=160, x1=505, y1=340))
    )
    assert not any(
        f.details["issue_type"] == "table_numbered_title_review"
        for f in check_pdf_captions(document)
    )


def test_web_review_is_complete_and_keeps_separate_figure_warning() -> None:
    document = _sample("unrelated figure")
    report = audit_findings_to_json_dict(check_pdf_captions(document), {"audit_type": "pdf"})
    view = build_report_view(report, pdf_page_sizes=[(p.width, p.height) for p in document.pages])
    cards = {f.issue_type: f for f in view.findings if f.page == 3 and f.rule_id == "P017"}
    assert cards["missing_terminal_punctuation"].has_highlight
    grid = cards["table_numbered_title_review"]
    assert grid.has_highlight and grid.bbox == (120, 190, 480, 280)
    assert "data grid" in grid.polished_comment
    assert grid.suggested_fix.startswith("If this is a separate table")
    assert grid.suggested_fix.endswith("List of Tables.")
