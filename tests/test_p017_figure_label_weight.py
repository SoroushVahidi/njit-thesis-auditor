"""P017 figure label weight requires matching body and list evidence."""

from __future__ import annotations

import pymupdf
import pytest

from njit_auditor.models import AuditFinding
from njit_auditor.pdf_layout import load_pdf_layout
from njit_auditor.pdf_models import (
    BBox,
    PdfDocument,
    PdfPage,
    PdfTextBlock,
    PdfTextLine,
    PdfTextSpan,
    format_bbox_detail,
)
from njit_auditor.rules.pdf_captions import check_pdf_captions

_DESCRIPTION = "Temperature measurements over time."


def _row(text: str, y: float, left: float, right: float) -> PdfTextLine:
    box = BBox(x0=left, y0=y, x1=right, y1=y + 12)
    span = PdfTextSpan(text=text, bbox=box, font="Times-Roman", size=12)
    return PdfTextLine(text=text, bbox=box, spans=[span], baseline_y=y + 10)


def _page(number: int, lines: list[PdfTextLine]) -> PdfPage:
    block = PdfTextBlock(
        text="\n".join(line.text for line in lines), lines=lines,
        bbox=BBox(x0=108, y0=72, x1=540, y1=650),
    )
    return PdfPage(page_number=number, width=612, height=792, text_blocks=[block])


def _sample(*, split: bool = False) -> PdfDocument:
    front = _page(1, [
        _row("LIST OF FIGURES", 72, 230, 390),
        _row("1.1  " + _DESCRIPTION + " ............... 7", 130, 108, 540),
        _row("1.2  Additional samples. .................. 8", 154, 108, 540),
    ])
    label = _row("Figure 1.1:", 380, 108, 167)
    description = _row(_DESCRIPTION, 380, 175, 417)
    rows = [label]
    if split:
        rows.append(description)
    else:
        label.text_with_separators = label.text + " " + description.text
        label.text = "Figure1.1:" + description.text
        label.spans.extend(description.spans)
        label.bbox = label.bbox.model_copy(update={"x1": 417})
    return PdfDocument(path="invented.pdf", pages=[front, _page(2, rows)])


@pytest.mark.parametrize("split", [True, False])
def test_figure_label_warning_targets_label_only(split: bool) -> None:
    doc = _sample(split=split)
    finding, = check_pdf_captions(doc)
    assert finding.rule_id == "P017" and finding.page == 2
    assert finding.details["issue_type"] == "figure_label_not_bold"
    label = doc.pages[1].text_blocks[0].lines[0].spans[0]
    assert finding.details["bbox"] == format_bbox_detail(label.bbox)
    assert "bold" in finding.details["suggested_fix"]


@pytest.mark.parametrize("case", [
    "bold", "extracted", "unknown", "no-list", "different-title", "different-row", "table",
    "no-colon", "references",
])
def test_no_weight_warning_without_corroborated_regular_label(case: str) -> None:
    doc = _sample(split=True)
    rows = doc.pages[1].text_blocks[0].lines
    label = rows[0].spans[0]
    if case == "bold":
        label.bold = True
    elif case == "extracted":
        label.extracted_bold = True
    elif case == "unknown":
        label.font = None
    elif case == "no-list":
        doc.pages.pop(0)
    elif case == "different-title":
        rows[1].text = "Different observations."
    elif case == "different-row":
        rows[1].bbox = BBox(x0=175, y0=420, x1=417, y1=432)
    elif case == "table":
        rows[0].text = label.text = "Table 1.1:"
    elif case == "no-colon":
        rows[0].text = label.text = "Figure 1.1"
    elif case == "references":
        rows.insert(0, _row("REFERENCES", 72, 240, 360))
    assert not check_pdf_captions(doc)


def test_separate_number_span_must_also_be_regular() -> None:
    doc = _sample(split=True)
    row = doc.pages[1].text_blocks[0].lines[0]
    row.spans = [
        _row("Figure", 380, 108, 140).spans[0],
        _row("1.1:", 380, 143, 167).spans[0],
    ]
    finding, = check_pdf_captions(doc)
    assert finding.details["bbox"] == format_bbox_detail(row.bbox)
    row.spans[1].extracted_bold = True
    assert not check_pdf_captions(doc)


@pytest.mark.parametrize("split", [False, True])
def test_confirmed_colon_and_weight_share_label_card(split: bool) -> None:
    from njit_auditor.report_outputs import audit_findings_to_json_dict
    from njit_auditor.report_view import build_report_view

    findings = check_pdf_captions(_sample(split=split))
    view = build_report_view(audit_findings_to_json_dict(findings, {"audit_type": "pdf"}))
    card, = view.findings
    assert card.issue_type == "figure_label_not_bold"
    assert "colon" in card.polished_comment.lower()
    assert "remove the colon" in card.suggested_fix.lower()
    assert "bold" in card.suggested_fix.lower()
    assert "period" not in card.suggested_fix.lower()


def test_legacy_weight_finding_does_not_assume_a_separator() -> None:
    from njit_auditor.polished_comments import build_polished_comment

    message = build_polished_comment(rule_id="P017", issue_type="figure_label_not_bold", page=4)
    assert "colon" not in message.lower()
    assert "regular type" in message.lower()


def test_description_colon_is_not_a_label_separator() -> None:
    doc = _sample(split=True)
    rows = doc.pages[1].text_blocks[0].lines
    rows[0].text = rows[0].spans[0].text = "Figure 1.1"
    rows[1].text = rows[1].spans[0].text = "Temperature: measurements over time."
    doc.pages[0].text_blocks[0].lines[1] = _row("1.1 " + rows[1].text + " .... 7", 130, 108, 540)
    assert not check_pdf_captions(doc)


def _wrapped_labels(change: str = "") -> list[AuditFinding]:
    with pymupdf.open() as pdf:
        listing = pdf.new_page(width=612, height=792)
        listing.insert_text((250, 90), "LIST OF FIGURES", fontname="Times-Bold")
        head = "Observed temperatures during"
        tail = "field measurements near the coast."
        fragment = "winter" if change == "margin" else "summer"
        for y in ([135, 185] if change == "duplicate" else [135]):
            listing.insert_text((108, y), "2.1")
            listing.insert_text((140, y), head)
            listing.insert_text((415, y), fragment)
            listing.insert_text((150, y + 14), tail + " " + "." * 50 + " 15")
        listing.insert_text((108, 235), "2.2 Additional samples. .................. 15")
        page = pdf.new_page(width=612, height=792)
        page.insert_text(
            (108, 250), "Figure 2.1:", fontname="Times-Bold" if change == "bold" else "Times-Roman",
        )
        page.insert_text((180, 250), head + " summer")
        page.insert_text((108, 264), tail.replace("coast", "lake") if change == "tail" else tail)
        page.insert_text((108, 480), "Figure 2.2:", fontname="Times-Roman")
        page.insert_text((180, 480), "Additional samples.")
        page.insert_text((306, 755), "16" if change == "folio" else "15", fontsize=12)
        model = load_pdf_layout(pdf.tobytes())
    return [
        f for f in check_pdf_captions(model) if f.details["issue_type"] == "figure_label_not_bold"
    ]


def test_wrapped_list_fragment_restores_only_the_missing_label() -> None:
    from njit_auditor.report_outputs import audit_findings_to_json_dict
    from njit_auditor.report_view import build_report_view
    from njit_auditor.web_app import _highlight_boxes_by_page

    findings = _wrapped_labels()
    assert len(findings) == 2
    report = audit_findings_to_json_dict(findings, {"audit_type": "pdf"})
    cards = build_report_view(report).findings
    assert len(cards) == 2
    for card, item, y in zip(cards, report["findings"], (250, 480), strict=True):
        assert card.page == 2 and card.has_highlight
        assert "bold" in card.suggested_fix and "colon" in card.suggested_fix
        (box,) = _highlight_boxes_by_page([item])[2]
        assert box[0] == 108 and box[2] < 180 and box[1] < y < box[3]


@pytest.mark.parametrize("change", ["bold", "margin", "tail", "folio", "duplicate"])
def test_incomplete_wrapped_evidence_preserves_only_the_other_label(change: str) -> None:
    (other,) = _wrapped_labels(change)
    assert float(other.details["bbox"].split(",")[1]) > 450
