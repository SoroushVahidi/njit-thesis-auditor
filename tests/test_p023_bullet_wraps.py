"""Only the internal pitch of an anchored hanging bullet is at issue."""

from __future__ import annotations

import pytest

from njit_auditor.pdf_models import (
    BBox,
    PdfDocument,
    PdfPage,
    PdfTextBlock,
    PdfTextLine,
    PdfTextSpan,
)
from njit_auditor.rules.pdf_body_spacing import check_pdf_body_spacing


def _row(y: float, text: str, x: float, *, bullet: bool = False) -> PdfTextLine:
    def span(left: float, right: float, value: str) -> PdfTextSpan:
        return PdfTextSpan(
            text=value, font="Times-Roman", size=12, baseline_y=y + 9,
            bbox=BBox(x0=left, y0=y, x1=right, y1=y + 12),
        )

    spans = [span(x, 540, text)]
    if bullet:
        spans.insert(0, span(x - 12, x - 6, "•"))
    return PdfTextLine(
        text="".join(s.text for s in spans), spans=spans, baseline_y=y + 9,
        bbox=BBox(x0=spans[0].bbox.x0, y0=y, x1=540, y1=y + 12),
    )


def _sample(pitch: float, *, second_bullet: bool = False, x: float = 138) -> PdfDocument:
    rows = [
        _row(210, "Samples from separate trials are measured under", 138, bullet=True),
        _row(210 + pitch, "controlled conditions.", x, bullet=second_bullet),
    ]
    block = PdfTextBlock(text="", lines=rows, bbox=BBox(x0=108, y0=210, x1=540, y1=260))
    page = PdfPage(page_number=1, width=612, height=792, text_blocks=[block])
    return PdfDocument(path="synthetic.pdf", pages=[page])


def test_hanging_wrap_internal_pitch_has_distinct_advice() -> None:
    finding, = check_pdf_body_spacing(_sample(24))
    assert finding.rule_id == "P023"
    assert finding.details["issue_type"] == "bullet_item_not_single_spaced"
    assert finding.details["bbox"] == "126.0,210.0,540.0,246.0"
    assert "within" in finding.details["suggested_fix"]
    assert "Samples" not in str(finding.details)


@pytest.mark.parametrize("pitch", [12, 14, 18, 36])
def test_single_wrap_or_unrelated_gap(pitch: float) -> None:
    assert not check_pdf_body_spacing(_sample(pitch))


def test_distinct_items_and_return_to_paragraph_are_exempt() -> None:
    assert not check_pdf_body_spacing(_sample(24, second_bullet=True))
    assert not check_pdf_body_spacing(_sample(24, x=108))


@pytest.mark.parametrize("case", ["unknown", "different-font", "front", "references", "prose"])
def test_require_explicit_body_list_evidence(case: str) -> None:
    doc = _sample(24)
    rows = doc.pages[0].text_blocks[0].lines
    if case == "unknown":
        rows[1].baseline_y = None
    elif case == "different-font":
        rows[1].spans[0].size = 10
    elif case == "front":
        rows.insert(0, _row(72, "BIOGRAPHICAL SKETCH", 240))
    elif case == "references":
        rows.insert(0, _row(72, "REFERENCES", 240))
    else:
        rows[0] = _row(210, "An ordinary sentence flows onto a second row", 108)
    assert not check_pdf_body_spacing(doc)


@pytest.mark.parametrize("variant", ["label", "column", "second-bullet", "offset", "distant"])
def test_split_opening_row_needs_an_inline_label(variant: str) -> None:
    doc = _sample(24)
    rows = doc.pages[0].text_blocks[0].lines
    label = _row(210, "Trial:" if variant != "column" else "Trial", 138, bullet=True)
    label.bbox.x1 = label.spans[-1].bbox.x1 = 180
    prose = _row(
        210, "Measurements are collected from independent groups using",
        310 if variant == "distant" else 192, bullet=variant == "second-bullet",
    )
    if variant == "offset":
        prose.baseline_y = 223
    rows[:1] = [label, prose]
    findings = check_pdf_body_spacing(doc)
    if variant == "label":
        finding, = findings
        assert finding.details["issue_type"] == "bullet_item_not_single_spaced"
        assert finding.details["bbox"] == "126.0,210.0,540.0,246.0"
    else:
        assert not findings


@pytest.mark.parametrize(
    "case", ["matched", "regular", "mixed", "bold-prose", "column", "single", "offset"],
)
def test_split_period_label_requires_bold_lead_and_regular_prose(case: str) -> None:
    doc = _sample(14 if case == "single" else 24)
    rows = doc.pages[0].text_blocks[0].lines
    label = _row(210, "Trial", 138, bullet=True)
    label.spans[-1].bbox.x1 = 164
    label.spans[-1].bold = case != "regular"
    tail = _row(210, "group" if case == "column" else "group.", 168)
    tail.spans[0].bold = case not in {"regular", "mixed"}
    label.text += " " + tail.text
    label.spans.extend(tail.spans)
    label.bbox.x1 = label.spans[-1].bbox.x1 = 204
    prose = _row(210, "Measurements are collected from independent groups using", 215)
    prose.spans[0].bold = case == "bold-prose"
    if case == "offset":
        prose.baseline_y = 220
    rows[:1] = [label, prose]
    findings = check_pdf_body_spacing(doc)
    if case == "matched":
        (finding,) = findings
        assert finding.details["issue_type"] == "bullet_item_not_single_spaced"
        assert finding.details["bbox"] == "126.0,210.0,540.0,246.0"
        assert "Single-space" in finding.details["suggested_fix"]
    else:
        assert not findings
