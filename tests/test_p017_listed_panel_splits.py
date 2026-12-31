"""A list entry can identify both halves of a multipart figure description."""

import pymupdf
import pytest

from njit_auditor.pdf_layout import load_pdf_layout
from njit_auditor.pdf_models import PdfDocument
from njit_auditor.report_outputs import audit_findings_to_json_dict
from njit_auditor.report_view import build_report_view
from njit_auditor.rules.pdf_caption_continuations import (
    detect_logical_caption_lines,
    listed_panel_splits,
)
from njit_auditor.rules.pdf_captions import check_pdf_captions

_START = "a) Initial readings at dawn."
_MIDDLE = "b) Measurements near"
_END = "the coast during the next observation."


def _document(
    *, number: str = "2.3", listed_end: str = _END, marker: str = "a)",
    folio: str = "11", printed: str = "11", title: str = "LIST OF FIGURES",
    duplicate: bool = False, graphic: bool = True, bold: bool = True,
    tail_x: int = 108, tail_y: int = 84, bottom: int = 713, leaders: str = "",
    middle: str = _MIDDLE, listed_middle: str | None = None,
) -> PdfDocument:
    start = _START.replace("a)", marker)
    with pymupdf.open() as pdf:
        listing = pdf.new_page(width=612, height=792)
        listing.insert_text((218, 82), title, fontname="tibo")
        for y in ([154, 224] if duplicate else [154]):
            listing.insert_text(
                (108, y), f"{number}     {start} {listed_middle or middle}", fontname="tiro",
            )
            listing.insert_text((144, y + 14), listed_end + leaders, fontname="tiro")
            listing.insert_text((527, y + 14), folio, fontname="tiro")
        body = pdf.new_page(width=612, height=792)
        if graphic:
            image = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 5, 5), False)
            image.clear_with(141)
            body.insert_image(
                pymupdf.Rect(108, bottom - 170, 520, bottom - 28),
                pixmap=image, keep_proportion=False,
            )
        label = "Figure 2.3"
        font = "tibo" if bold else "tiro"
        body.insert_text((108, bottom), label, fontname=font, fontsize=12)
        x = 108 + pymupdf.get_text_length(label, fontname=font, fontsize=12)
        body.insert_text((x, bottom), ". " + start, fontname="tiro", fontsize=12)
        body.insert_text((108, bottom + 14), middle, fontname="tiro", fontsize=12)
        body.insert_text((300, 758), "10", fontname="tiro")
        tail = pdf.new_page(width=612, height=792)
        tail.insert_text((tail_x, tail_y), _END, fontname="tiro", fontsize=12)
        tail.insert_text((300, 758), printed, fontname="tiro")
        return load_pdf_layout(pdf.tobytes())


@pytest.mark.parametrize("leaders", ["", "..........."])
def test_exact_list_reconstructs_both_pages_only_for_the_split_warning(leaders: str) -> None:
    doc = _document(leaders=leaders)
    assert not detect_logical_caption_lines(doc)
    (split,) = listed_panel_splits(doc, [])
    assert split.caption_body == f"{_START} {_MIDDLE} {_END}"
    assert _MIDDLE in split.raw_text
    assert not listed_panel_splits(doc, [split])
    (issue,) = [f for f in check_pdf_captions(doc) if f.page in (2, 3)]
    assert issue.rule_id == "P017" and issue.page == 2
    assert issue.details["issue_type"] == "figure_description_spans_pages"
    assert issue.details["caption_start_document_page_label"] == "10"
    assert issue.details["caption_end_document_page_label"] == "11"
    assert issue.details["caption_start_page"] == "2"
    assert issue.details["caption_end_page"] == "3"
    assert float(issue.details["caption_start_bbox"].split(",")[1]) > 650
    assert float(issue.details["caption_end_bbox"].split(",")[1]) < 90


@pytest.mark.parametrize("doc", [
    _document(number="2.4"), _document(listed_end="the coast."),
    _document(folio="1", leaders="1"), _document(listed_end=_END.upper()),
    _document(listed_end=_END.replace("next", "last")),
    _document(folio="10"), _document(printed="12", folio="12"),
    _document(title="LIST OF TABLES"), _document(duplicate=True),
    _document(graphic=False), _document(bold=False), _document(marker="c)"),
    _document(middle="Other measurements near"), _document(listed_middle="b) Changes near"),
    _document(tail_x=112), _document(tail_y=165), _document(bottom=650),
])
def test_panel_text_alone_does_not_authorize_a_split(doc: PdfDocument) -> None:
    assert not any(f.details["issue_type"] == "figure_description_spans_pages"
                   for f in check_pdf_captions(doc))


@pytest.mark.parametrize(("tail_x", "expected"), [(105, 1), (111, 1), (104, 0), (112, 0)])
def test_panel_match_respects_existing_continuation_margin(tail_x: int, expected: int) -> None:
    doc = _document(tail_x=tail_x)
    assert len(listed_panel_splits(doc, [])) == expected


@pytest.mark.parametrize(("excess", "multiple", "resize"), [
    (-1, False, False), (0, False, False), (1, False, True), (1, True, False),
])
def test_size_advice_requires_one_oversized_assembly(
    excess: int, multiple: bool, resize: bool,
) -> None:
    doc = _document()
    (caption,) = listed_panel_splits(doc, [])
    start, end = caption.fragments
    page = doc.pages[1]
    (graphic,) = page.graphic_blocks
    # A letter page has 648 pt between its one-inch top and bottom margins.
    height = 648 + excess - start.bbox.height - end.bbox.height
    graphic.bbox.y0 = graphic.bbox.y1 - height
    if multiple:
        page.graphic_blocks.append(graphic.model_copy(deep=True))
    (notice,) = [f for f in check_pdf_captions(doc)
                 if f.details["issue_type"] == "figure_description_spans_pages"]
    fix = notice.details["suggested_fix"]
    report = audit_findings_to_json_dict([notice], {"audit_type": "pdf"})
    view = build_report_view(report, pdf_page_sizes=[(p.width, p.height) for p in doc.pages])
    (card,) = view.findings
    assert card.suggested_fix == fix
    assert "pages 2 and 3" in fix and "complete description" in fix
    assert ("proportionally" in fix) == resize
    if resize:
        assert "readable" in fix and "reflow" in fix
    else:
        assert "where possible" in fix
