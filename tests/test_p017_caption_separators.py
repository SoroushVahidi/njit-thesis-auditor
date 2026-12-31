"""Spaces stored in standalone PDF spans can be absent from the legacy line."""

from __future__ import annotations

import pytest

from njit_auditor.pdf_models import (
    BBox,
    PdfDocument,
    PdfGraphicBlock,
    PdfPage,
    PdfTextBlock,
    PdfTextLine,
    PdfTextSpan,
    format_bbox_detail,
)
from njit_auditor.rules.pdf_captions import check_pdf_captions


def _document(*rows: str, styled: bool = True, image: bool = False) -> PdfDocument:
    lines = []
    for i, row in enumerate(rows):
        y = 200 + 14 * i
        box = BBox(x0=108, y0=y, x1=490, y1=y + 12)
        spans = [
            PdfTextSpan(text=word, bbox=box, font="Times", size=12,
                        bold=styled and i == 0 and j < 2)
            for j, word in enumerate(row.split())
        ]
        lines.append(PdfTextLine(
            text=row.replace(" ", ""),
            text_with_separators=row,
            bbox=box, spans=spans,
        ))
    block = PdfTextBlock(
        lines=lines, text="", bbox=BBox(x0=108, y0=200, x1=490, y1=lines[-1].bbox.y1),
    )
    page = PdfPage(page_number=1, width=612, height=792, text_blocks=[block])
    if image:
        page.graphic_blocks.append(PdfGraphicBlock(bbox=BBox(x0=108, y0=85, x1=490, y1=194)))
    return PdfDocument(path="synthetic.pdf", pages=[page])


@pytest.mark.parametrize("tail", [(), ("across two independent groups",)])
def test_figure_missing_period_targets_final_row(tail: tuple[str, ...]) -> None:
    doc = _document("Figure 2.12 Observations from the second trial", *tail)
    finding, = check_pdf_captions(doc)
    assert finding.details["issue_type"] == "missing_terminal_punctuation"
    last = doc.pages[0].text_blocks[0].lines[-1]
    assert finding.details["bbox"] == format_bbox_detail(last.bbox)
    assert finding.details["line_preview"] == last.text_with_separators
    assert last.text != last.text_with_separators


@pytest.mark.parametrize("number", ["2.4", "A.1", "B.1.2"])
def test_table_with_period_keeps_title_policy(number: str) -> None:
    doc = _document(f"Table {number} Results of Independent Trials.")
    finding, = check_pdf_captions(doc)
    assert finding.details["issue_type"] == "unexpected_terminal_period"


@pytest.mark.parametrize("row", [
    "Figure 2.12 Observations from the second trial.",
    "Table 2.4 Results of Independent Trials",
    "Figure 2.12 shows the measurements from both trials",
    "Figure 2.12d Unequal trial durations",
    "Figure 2.12 The observed difference is small",
    "Figure 2.12 Short",
    "Figure2.12 Observations from the second trial",
])
def test_no_inferred_separators_or_prose_findings(row: str) -> None:
    assert not check_pdf_captions(_document(row))


def test_unstyled_prose_reference_is_not_a_caption() -> None:
    doc = _document("Figure 2.1 Measurement details appear elsewhere", styled=False)
    assert not check_pdf_captions(doc)


def test_regular_reference_in_wrap_does_not_end_the_caption() -> None:
    doc = _document(
        "Figure 2.1 Comparison of measurements for",
        "the baseline against the data in",
        "Figure 2.2 across both groups.",
    )
    assert not check_pdf_captions(doc)


def test_multisentence_recovery_requires_a_graphic_and_a_styled_label() -> None:
    rows = ("Figure 2.1 Profiles of sensors. Samples were taken",
            "during calibration runs")
    assert not check_pdf_captions(_document(*rows))
    assert not check_pdf_captions(_document(*rows, image=True, styled=False))
    finding, = check_pdf_captions(_document(*rows, image=True))
    assert finding.details["issue_type"] == "missing_terminal_punctuation"


def test_bold_heading_and_partly_styled_label_are_not_recovered() -> None:
    doc = _document("Table A.1 Results of Independent Trials.")
    spans = doc.pages[0].text_blocks[0].lines[0].spans
    spans[1].bold = False
    assert not check_pdf_captions(doc)
    for span in spans:
        span.bold = True
    assert not check_pdf_captions(doc)


@pytest.mark.parametrize("period", ["", "."])
@pytest.mark.parametrize("wrap", [False, True])
def test_script_split_uses_real_end_of_description(period: str, wrap: bool) -> None:
    doc = _document("Figure 2.1 Comparison of measurements for", "samples of gas")
    page = doc.pages[0]
    last = page.text_blocks[0].lines[-1]
    last.bbox.x1 = 250
    last.spans.append(PdfTextSpan(text="x", bbox=last.bbox, size=8))
    last.text += "x"
    last.text_with_separators = "samples of gas x"
    box = BBox(x0=248, y0=216, x1=390, y1=227)
    text = "2 in both groups" + ("" if wrap else period)
    fragment = PdfTextLine(
        text=text, bbox=box, spans=[
            PdfTextSpan(text="2", size=8, bbox=box),
            PdfTextSpan(text=text[1:], size=12, bbox=box),
        ],
    )
    rows = [fragment]
    if wrap:
        rows.append(PdfTextLine(
            text="during calibration" + period,
            bbox=BBox(x0=108, y0=228, x1=202, y1=240),
        ))
    page.text_blocks.append(PdfTextBlock(lines=rows, text=text, bbox=box))
    findings = check_pdf_captions(doc)
    if period:
        assert not findings
    else:
        finding, = findings
        assert finding.details["issue_type"] == "missing_terminal_punctuation"
        assert finding.details["line_preview"].endswith("calibration" if wrap else "groups")
    assert last.bbox.x1 == 250


@pytest.mark.parametrize("period", ["", "."])
def test_sentence_case_is_independent_of_missing_terminal_period(period: str) -> None:
    doc = _document(
        "Figure 2.1 Measurements Taken During Independent Trials",
        "Across Multiple Sample Groups" + period,
    )
    findings = check_pdf_captions(doc)
    issues = [f.details["issue_type"] for f in findings]
    assert issues.count("possible_sentence_case_issue") == 1
    assert issues.count("missing_terminal_punctuation") == int(not period)
    if not period:
        assert findings[0].details["bbox"] == format_bbox_detail(
            doc.pages[0].text_blocks[0].lines[-1].bbox
        )


def test_ordinary_unpunctuated_description_keeps_only_punctuation_warning() -> None:
    doc = _document("Figure 2.1 Measurements taken during independent sample trials")
    finding, = check_pdf_captions(doc)
    assert finding.details["issue_type"] == "missing_terminal_punctuation"
