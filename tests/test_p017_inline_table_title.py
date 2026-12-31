"""A style boundary separates a table title from its explanatory prose."""

import pytest

from njit_auditor.pdf_models import (
    BBox,
    PdfDocument,
    PdfPage,
    PdfTextBlock,
    PdfTextLine,
    PdfTextSpan,
)
from njit_auditor.rules.pdf_captions import check_pdf_captions

_TITLE = "Results of testing water samples across seasons."
_NOTE = "These results are preliminary."


def _line(text: str, y: float) -> PdfTextLine:
    box = BBox(x0=108, y0=y, x1=540, y1=y + 12)
    span = PdfTextSpan(text=text, bbox=box, font="Times-Roman", size=12)
    return PdfTextLine(text=text, bbox=box, spans=[span])


def _page(n: int, lines: list[PdfTextLine]) -> PdfPage:
    box = BBox(x0=108, y0=72, x1=540, y1=650)
    block = PdfTextBlock(text="", lines=lines, bbox=box)
    return PdfPage(page_number=n, width=612, height=792, text_blocks=[block])


def _sample(
    number: str = "A.1", title: str = _TITLE, note: str = _NOTE,
) -> PdfDocument:
    listing = _page(1, [
        _line("LIST OF TABLES", 72),
        _line(f"{number}  {title} {note} ............... 7", 130),
        _line("2.3  Additional Samples .................. 8", 154),
    ])
    source = f"Table {number} {title} {note}"
    row = _line(source.replace(" ", ""), 210)
    row.text_with_separators = source
    row.spans = [
        PdfTextSpan(
            text=text, font="Times-Bold" if bold else "Times-Roman", bold=bold, size=12,
            bbox=BBox(x0=left, x1=right, y0=210, y1=222),
        )
        for text, left, right, bold in [
            ("Table", 108, 135, True), (number, 139, 155, True),
            (title, 160, 406, True), (note.split()[0], 411, 438, False),
            (note.split(" ", 1)[1], 440, 540, False),
        ]
    ]
    return PdfDocument(path="sample.pdf", pages=[listing, _page(2, [row])])


@pytest.mark.parametrize("number", ["A.1", "2.1"])
def test_note_is_outside_title_and_highlights(number: str) -> None:
    findings = [f for f in check_pdf_captions(_sample(number)) if f.page == 2]
    assert sorted(f.details["issue_type"] for f in findings) == [
        "possible_title_case_issue", "unexpected_terminal_period",
    ]
    for finding in findings:
        assert float(finding.details["bbox"].split(",")[2]) == 406
        assert "preliminary" not in str(finding.details)
        if finding.details["issue_type"] == "possible_title_case_issue":
            assert finding.details["title_case_context"] == _TITLE
            assert finding.details["title_case_corrected"].startswith("Results of Testing")


@pytest.mark.parametrize("case", [
    "no-list", "wrong-number", "different-title", "no-break", "regular-title",
    "unknown-style", "references", "no-period", "lowercase-tail",
])
def test_require_number_title_and_style_evidence(case: str) -> None:
    doc = _sample(
        title=_TITLE.rstrip(".") if case == "no-period" else _TITLE,
        note=_NOTE.lower() if case == "lowercase-tail" else _NOTE,
    )
    lines = doc.pages[1].text_blocks[0].lines
    row = lines[0]
    if case == "no-list":
        doc.pages.pop(0)
    elif case in {"wrong-number", "different-title"}:
        number, title = ("B.1", _TITLE) if case == "wrong-number" else ("A.1", "Other Results")
        doc.pages[0].text_blocks[0].lines[1] = _line(f"{number}  {title} ....... 7", 130)
    elif case == "no-break":
        row.spans[3].bold = row.spans[-1].bold = True
    elif case == "regular-title":
        row.spans[2].bold = False
    elif case == "unknown-style":
        row.spans[3].font = None
    elif case == "references":
        lines.insert(0, _line("REFERENCES", 72))
    assert not [f for f in check_pdf_captions(doc) if f.page == 2]


def test_correct_capitalization_still_checks_the_title_period() -> None:
    doc = _sample(title="Results of Testing Water Samples across Seasons.")
    findings = [f for f in check_pdf_captions(doc) if f.page == 2]
    assert [f.details["issue_type"] for f in findings] == ["unexpected_terminal_period"]


def test_abbreviated_ending_is_not_a_clear_title_boundary() -> None:
    doc = _sample(title="Measurements from the U.S.")
    assert not [f for f in check_pdf_captions(doc) if f.page == 2]


def _with_peer() -> PdfDocument:
    doc = _sample()
    peer = _line("Table 2.3 Additional Samples", 130)
    peer.spans = [
        PdfTextSpan(
            text="Table 2.3", font="Times-Bold", bold=True, size=12,
            bbox=BBox(x0=108, y0=130, x1=155, y1=142),
        ),
        PdfTextSpan(
            text="Additional Samples", font="Times-Roman", size=12,
            bbox=BBox(x0=160, y0=130, x1=266, y1=142),
        ),
    ]
    doc.pages[1].text_blocks[0].lines.append(peer)
    return doc


def test_regular_listed_peer_confirms_bold_title_but_not_label_or_note() -> None:
    findings = [f for f in check_pdf_captions(_with_peer()) if f.page == 2]
    assert sorted(f.details["issue_type"] for f in findings) == [
        "possible_title_case_issue", "table_title_bold", "unexpected_terminal_period",
    ]
    weight, = [f for f in findings if f.details["issue_type"] == "table_title_bold"]
    assert weight.rule_id == "P017"
    assert weight.details["bbox"] == "160.0,210.0,406.0,222.0"
    assert "regular" in weight.details["suggested_fix"]


@pytest.mark.parametrize("case", [
    "other-page", "different-entry", "unknown-peer", "bold-peer", "unsplit-label",
])
def test_no_weight_inference_without_a_clear_local_contrast(case: str) -> None:
    doc = _with_peer()
    rows = doc.pages[1].text_blocks[0].lines
    target, peer = rows
    if case == "other-page":
        doc.pages.append(_page(3, [rows.pop()]))
    elif case == "different-entry":
        doc.pages[0].text_blocks[0].lines[-1] = _line("2.3 Other Samples ........ 8", 154)
    elif case == "unknown-peer":
        peer.spans[-1].font = None
    elif case == "bold-peer":
        peer.spans[-1].extracted_bold = True
    elif case == "unsplit-label":
        target.spans[1].text += " " + target.spans.pop(2).text
    findings = [f for f in check_pdf_captions(doc) if f.page == 2]
    assert sorted(f.details["issue_type"] for f in findings) == [
        "possible_title_case_issue", "unexpected_terminal_period",
    ]
