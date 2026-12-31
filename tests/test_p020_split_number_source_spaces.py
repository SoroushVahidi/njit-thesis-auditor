"""P020 reads explicit spaces when a bold level-two number identifies the title."""

import pytest

from njit_auditor.pdf_models import (
    BBox,
    PdfDocument,
    PdfPage,
    PdfTextBlock,
    PdfTextLine,
    PdfTextSpan,
)
from njit_auditor.rules.pdf_title_capitalization import check_pdf_title_capitalization


def _row(text: str, left: float, y: float, *, bold: bool = True) -> PdfTextLine:
    spans = []
    x = left
    for word in text.split():
        box = BBox(x0=x, y0=y, x1=x + 6 * len(word), y1=y + 12)
        spans.append(PdfTextSpan(
            text=word, size=12, font="Times-Bold" if bold else "Times-Roman", bold=bold, bbox=box,
        ))
        x = box.x1 + 4
    return PdfTextLine(
        text="".join(text.split()), text_with_separators=text, spans=spans,
        bbox=BBox(x0=left, y0=y, x1=x - 4, y1=y + 12),
    )


def _check(rows: list[PdfTextLine]) -> list:
    blocks = [PdfTextBlock(lines=[row], bbox=row.bbox, text=row.text) for row in rows]
    page = PdfPage(page_number=1, width=612, height=792, text_blocks=blocks)
    return check_pdf_title_capitalization(PdfDocument(path="example.pdf", pages=[page]))


def test_only_capitalize_ordinary_words_in_a_confirmed_level_two_heading() -> None:
    number = _row("2.3", 108, 220)
    title = _row("Field observations of eBrand sensor arrays", 145, 220)
    finding, = _check([number, title])
    assert finding.details["title_case_corrected"] == "Field Observations of eBrand Sensor Arrays"
    assert finding.details["flagged_word"] == "observations"
    assert finding.details["bbox"].startswith("145.0,220.0,")


@pytest.mark.parametrize("case", [
    "level3", "no-number", "different-row", "regular", "no-spaces", "correct", "prose",
    "distant", "disagreement",
])
def test_do_not_promote_ambiguous_or_sentence_case_rows(case: str) -> None:
    number = _row("2.3.1" if case == "level3" else "2.3", 108, 220)
    text = "Field observations of sensor arrays"
    if case == "correct":
        text = "Field Observations of Sensor Arrays"
    if case == "prose":
        text += "."
    title = _row(text, 155, 236 if case == "different-row" else 220, bold=case != "regular")
    if case == "no-spaces":
        title.text_with_separators = None
    if case == "distant":
        title.bbox.x0 = 240
    if case == "disagreement":
        title.text_with_separators = "Field observations ofsensor arrays"
    assert not _check([title] if case == "no-number" else [number, title])
