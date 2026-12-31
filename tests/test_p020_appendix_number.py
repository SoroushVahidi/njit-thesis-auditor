"""An appendix number is a structural prefix, even when its letter is an article."""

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


def _line(
    text: str, x: float, *, y: float = 150, bold: bool = True, glued: bool = False,
) -> PdfTextLine:
    spans = []
    start = x
    for word in text.split():
        box = BBox(x0=x, x1=x + 6 * len(word), y0=y, y1=y + 12)
        spans.append(PdfTextSpan(
            bbox=box, font="Times-Bold" if bold else "Times-Roman", size=12, bold=bold, text=word,
        ))
        x = box.x1 + 4
    return PdfTextLine(
        text=text.replace(" ", "") if glued else text,
        text_with_separators=text if glued else None,
        spans=spans, bbox=BBox(x0=start, x1=x - 4, y0=y, y1=y + 12),
    )


def _check(*lines: PdfTextLine) -> list:
    blocks = [PdfTextBlock(lines=[line], bbox=line.bbox, text=line.text) for line in lines]
    page = PdfPage(page_number=1, width=612, height=792, text_blocks=blocks)
    return check_pdf_title_capitalization(PdfDocument(path="synthetic.pdf", pages=[page]))


@pytest.mark.parametrize("glued", [True, False])
def test_appendix_letter_and_leading_article_are_distinct(glued: bool) -> None:
    title = _line("The Results Of Local Measurements", 146, glued=glued)
    finding, = _check(_line("A.12", 108), title)
    assert finding.rule_id == "P020"
    assert finding.details["title_case_corrected"] == "The Results of Local Measurements"
    assert finding.details["bbox"].startswith("146.0,150.0,")


def test_same_line_appendix_label_does_not_take_the_first_word_position() -> None:
    finding, = _check(_line("A.4 The Effects Of Rain", 108))
    assert finding.details["title_case_corrected"] == "A.4 The Effects of Rain"


@pytest.mark.parametrize("case", [
    "deeper", "unrelated", "regular", "regular_number", "distant", "ambiguous",
    "correct", "prose", "no_source", "disagreement", "wrapped",
])
def test_no_appendix_inference_from_ambiguous_lines(case: str) -> None:
    number = _line("A.2.3" if case == "deeper" else "A.2", 108, bold=case != "regular_number")
    text = "The Results of Rain" if case == "correct" else "The Results Of Rain"
    title = _line(
        text + ("." if case == "prose" else ""), 260 if case == "distant" else 142,
        y=170 if case == "wrapped" else 150, bold=case != "regular", glued=True,
    )
    if case == "no_source":
        title.text_with_separators = None
    if case == "disagreement":
        title.text_with_separators = "The ResultsOf Rain"
    lines = [] if case == "unrelated" else [number]
    if case == "ambiguous":
        lines.append(_line("Alternate", 137))
    assert not _check(*lines, title)
