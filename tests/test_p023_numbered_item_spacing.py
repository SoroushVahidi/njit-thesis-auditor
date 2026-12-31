"""Separate the first wrap inside an enumerated item from the gap between items."""

from __future__ import annotations

import pytest

from njit_auditor.finding_explanations import build_detailed_explanation
from njit_auditor.pdf_models import (
    BBox,
    PdfDocument,
    PdfPage,
    PdfTextBlock,
    PdfTextLine,
    PdfTextSpan,
)
from njit_auditor.report_outputs import audit_findings_to_json_dict
from njit_auditor.rules.pdf_body_spacing import check_pdf_body_spacing


def _line(y: float, x: float, right: float, *pieces: str) -> PdfTextLine:
    spans = []
    start = x
    for index, text in enumerate(pieces):
        end = right if index == len(pieces) - 1 else start + len(text) * 5
        spans.append(PdfTextSpan(
            text=text, size=12, baseline_y=y, font="Times-Roman",
            bbox=BBox(x0=start, x1=end, y0=y - 9, y1=y + 3),
        ))
        start = end + 5
    return PdfTextLine(
        text="".join(pieces), spans=spans, baseline_y=y,
        bbox=BBox(x0=x, x1=right, y0=y - 9, y1=y + 3),
    )


def _sample(*, pitch: float = 24, roman: bool = False) -> PdfDocument:
    lines = [
        _line(80, 240, 410, "CHAPTER 1"),
        _line(190, 108, 350, "The samples were grouped as follows:"),
        _line(214, 136, 419, "1.", "The initial sample was tested separately."),
        _line(238, 136, 540, "2.", "The remaining samples were collected over"),
        _line(238 + pitch, 108, 390, "several consecutive weeks."),
    ]
    if roman:
        lines[2:4] = [
            _line(214, 113, 419, "(", "i", ")", "The initial sample was tested separately."),
            _line(238, 108, 514, "(", "ii", ")", "The remaining samples were collected"),
            _line(241, 510, 540, "a", "over"),
        ]
        suffix = lines[4]
        suffix.spans[0].size = 8
        suffix.spans[1].baseline_y = 238.0001
        lines[5] = _line(238 + pitch, 143, 395, "several consecutive weeks.")
    block = PdfTextBlock(text="", lines=lines, bbox=BBox(x0=108, y0=70, x1=540, y1=345))
    page = PdfPage(page_number=1, width=612, height=792, text_blocks=[block])
    return PdfDocument(path="synthetic.pdf", pages=[page])


@pytest.mark.parametrize("roman", [False, True])
def test_identifies_only_the_wrap_and_explains_the_direction(roman: bool) -> None:
    doc = _sample(roman=roman)
    finding, = check_pdf_body_spacing(doc)
    assert finding.rule_id == "P023"
    issue = finding.details["issue_type"]
    assert issue == "numbered_item_not_single_spaced"
    assert finding.details["line_pitch_pt"] == "24.00"
    assert finding.details["bbox"] == "108.0,229.0,540.0,265.0"
    assert "samples" not in str(finding).lower()
    report = audit_findings_to_json_dict([finding], {"audit_type": "pdf"})
    assert report["findings"][0]["student_visible_problem"]
    explanation = build_detailed_explanation(
        rule_id="P023", issue_type=issue, details=finding.details, page=1, has_highlight=True,
    )
    assert "Single-space" in explanation and "between" in explanation


@pytest.mark.parametrize(("pitch", "warn"), [
    (12, False), (18, False), (22.9, False), (23, True), (25, True), (25.1, False), (36, False),
])
def test_existing_double_pitch_tolerance(pitch: float, warn: bool) -> None:
    assert bool(check_pdf_body_spacing(_sample(pitch=pitch))) is warn


@pytest.mark.parametrize("kind", [
    "no-intro", "isolated", "skip", "other-style", "next-item", "new-paragraph",
    "heading", "short", "different-size", "missing-baseline", "not-body", "references",
    "column", "detached", "non-script", "misaligned", "caption",
])
def test_preserve_non_list_and_continuation_exceptions(kind: str) -> None:
    doc = _sample(roman=kind in {"column", "non-script"})
    lines = doc.pages[0].text_blocks[0].lines
    if kind == "no-intro":
        lines[1].text = "The measurements are complete."
    elif kind == "isolated":
        lines.pop(2)
    elif kind in {"skip", "other-style"}:
        marker = "3." if kind == "skip" else "(ii)"
        lines[3] = _line(238, 136, 540, marker, "The remaining samples were collected over")
    elif kind == "next-item":
        lines[4] = _line(262, 136, 540, "3.", "The last sample was lost.")
    elif kind == "new-paragraph":
        lines[4] = _line(262, 136, 500, "A new paragraph begins here.")
    elif kind == "heading":
        lines[3].spans[1].bold = True
    elif kind == "short":
        lines[3] = _line(238, 136, 320, "2.", "The final samples")
    elif kind == "different-size":
        lines[4].spans[0].size = 10
    elif kind == "missing-baseline":
        lines[3].baseline_y = None
    elif kind == "not-body":
        lines.pop(0)
    elif kind == "references":
        lines.insert(1, _line(130, 250, 365, "REFERENCES"))
    elif kind == "column":
        lines[4].bbox.x0 = 520
    elif kind == "detached":
        lines[2].baseline_y = 188
    elif kind == "non-script":
        lines[4].spans[0].size = 12
    elif kind == "misaligned":
        lines[4] = _line(262, 220, 490, "several consecutive weeks.")
    elif kind == "caption":
        lines[4] = _line(262, 108, 410, "figure 2.1 Selected samples.")
    assert not check_pdf_body_spacing(doc)


def test_each_wrap_in_a_sequence_gets_its_own_box() -> None:
    doc = _sample()
    lines = doc.pages[0].text_blocks[0].lines
    lines.extend([
        _line(286, 136, 540, "3.", "An independent experiment was conducted at"),
        _line(310, 151, 493, "another laboratory."),
    ])
    first, second = check_pdf_body_spacing(doc)
    assert first.details["bbox"] == "108.0,229.0,540.0,265.0"
    assert second.details["bbox"] == "136.0,277.0,540.0,313.0"


def test_first_wrap_requires_a_corroborating_second_ordinal() -> None:
    doc = _sample()
    lines = doc.pages[0].text_blocks[0].lines
    lines[2:] = [
        _line(214, 136, 540, "1.", "The remaining samples were collected over"),
        _line(238, 108, 390, "several consecutive weeks."),
    ]
    assert not check_pdf_body_spacing(doc)
    lines.append(_line(262, 136, 419, "2.", "The last sample was tested separately."))
    finding, = check_pdf_body_spacing(doc)
    assert finding.details["bbox"] == "108.0,205.0,540.0,241.0"


def test_caption_intro_does_not_establish_a_body_list() -> None:
    doc = _sample()
    doc.pages[0].text_blocks[0].lines[1] = _line(190, 108, 420, "Figure 3.2 Samples:")
    assert not check_pdf_body_spacing(doc)


def test_gap_between_two_independent_items_is_not_a_wrap() -> None:
    doc = _sample()
    lines = doc.pages[0].text_blocks[0].lines
    lines[3:] = [_line(238, 136, 495, "2.", "The second sample was handled independently.")]
    assert not check_pdf_body_spacing(doc)
