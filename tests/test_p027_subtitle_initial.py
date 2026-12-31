"""Synthetic Level 1 chapter titles and listed Level 3 headings."""

import pytest

from njit_auditor.pdf_models import (
    BBox,
    PdfDocument,
    PdfPage,
    PdfTextBlock,
    PdfTextLine,
    PdfTextSpan,
)
from njit_auditor.polished_comments import resolve_suggested_fix_for_display
from njit_auditor.report_outputs import audit_findings_to_json_dict
from njit_auditor.rules.pdf_heading_levels import check_pdf_heading_level_styles

_ISSUE = "level3_subtitle_initial_lowercase"


def _block(text: str, y: float, left: float, right: float, bold: bool = True) -> PdfTextBlock:
    box = BBox(x0=left, x1=right, y0=y, y1=y + 12)
    span = PdfTextSpan(text=text, font="Test", size=12, bold=bold, bbox=box)
    line = PdfTextLine(text=text, spans=[span], bbox=box)
    return PdfTextBlock(text=text, lines=[line], bbox=box)


def _document(
    *, word: str = "testing", separator: str = ":", number: str = "1.2.3",
    folio: str = "2", heading: str = "TABLE OF CONTENTS", listed_suffix: str = "",
    bold: bool = True, y: float = 300,
) -> PdfDocument:
    prefix = "Synthetic methods" + separator
    suffix = "new samples"
    text = f"{prefix} {word} {suffix}"
    toc = PdfPage(page_number=1, width=612, height=792, text_blocks=[
        _block(heading, 70, 200, 448),
        _block(f"{number} {text}{listed_suffix} ....... {folio}", 180, 108, 540, False),
    ])
    start = PdfPage(page_number=2, width=612, height=792, text_blocks=[
        _block("CHAPTER 1 INTRODUCTION", 70, 200, 448),
    ])
    title = _block(text, y, 150, 390, bold)
    title.lines[0].spans = [
        _block(prefix, y, 150, 250, bold).lines[0].spans[0],
        _block(word, y, 255, 300, bold).lines[0].spans[0],
        _block(suffix, y, 305, 390, bold).lines[0].spans[0],
    ]
    body = PdfPage(page_number=3, width=612, height=792, text_blocks=[
        _block(number, y, 108, 136), title, _block("2", 750, 315, 325, False),
    ])
    return PdfDocument(path="synthetic", pages=[toc, start, body])


@pytest.mark.parametrize("y", [81, 300])
def test_listed_level_three_colon_targets_subtitle_only(y: float) -> None:
    (finding,) = check_pdf_heading_level_styles(_document(y=y))
    assert finding.details["issue_type"] == _ISSUE
    assert finding.details["bbox"] == f"255.0,{y:.1f},300.0,{y + 12:.1f}"
    assert finding.rule_id == "P027" and finding.page == 3
    report = audit_findings_to_json_dict([finding], {"audit_type": "pdf"})
    assert report["findings"][0]["student_visible_problem"]
    assert "after the colon" in resolve_suggested_fix_for_display("P027", _ISSUE)


@pytest.mark.parametrize("doc", [
    _document(word="Testing"), _document(word="NASA"), _document(word="pH"),
    _document(word="eBay"), _document(word="a"), _document(word="x-axis"),
    _document(separator=";"), _document(separator="—"), _document(number="1.2"),
    _document(number="1.2.3.4"), _document(folio="3"), _document(listed_suffix=" extra"),
    _document(heading="LIST OF FIGURES"), _document(bold=False),
])
def test_subtitle_requires_exact_level_title_folio_and_plain_word(doc: PdfDocument) -> None:
    assert not [f for f in check_pdf_heading_level_styles(doc) if f.details["issue_type"] == _ISSUE]


def _period_document(*, final: str = "measurements.", folio: str = "2") -> PdfDocument:
    import pymupdf

    from njit_auditor.pdf_layout import load_pdf_layout

    with pymupdf.open() as source:
        toc = source.new_page()
        toc.insert_text((205, 85), "TABLE OF CONTENTS")
        title = "Synthetic methods for repeated " + final
        toc.insert_text((108, 165), f"1.2.3 {title.rstrip('.')} .......... {folio}")
        chapter = source.new_page()
        chapter.insert_text((210, 85), "CHAPTER 1 INTRODUCTION")
        body = source.new_page()
        body.insert_text((108, 320), "1.2.3", fontname="tibo", fontsize=12)
        body.insert_text((162, 320), title, fontname="tibo", fontsize=12)
        body.insert_text((108, 350), "This is the opening paragraph of the section.")
        return load_pdf_layout(source.tobytes())


def test_listed_level_three_heading_highlights_only_terminal_period() -> None:
    doc = _period_document()
    (finding,) = check_pdf_heading_level_styles(doc)
    assert finding.rule_id == "P027" and finding.page == 3
    assert finding.details["issue_type"] == "level3_terminal_period"
    left, _, right, _ = map(float, finding.details["bbox"].split(","))
    assert right - left == pytest.approx(3.0)
    assert "period" in resolve_suggested_fix_for_display("P027", "level3_terminal_period")


@pytest.mark.parametrize("doc", [
    _period_document(final="measurements"), _period_document(final="U.S."),
    _period_document(final="Jr."), _period_document(final="etc."),
    _period_document(final="measurements..."), _period_document(folio="3"),
])
def test_level_three_period_requires_listed_unambiguous_ending(doc: PdfDocument) -> None:
    assert not [f for f in check_pdf_heading_level_styles(doc)
                if f.details["issue_type"] == "level3_terminal_period"]


def _wrapped_chapter(
    *, center: float = 210, child: str = "3.1 Study Design", bold: bool = True,
    label: str = "CHAPTER 3", tail: str = "SAMPLE COLLECTION", y: float = 110,
    first_center: float = 324, label_center: float = 324,
) -> PdfDocument:
    page = PdfPage(page_number=1, width=612, height=792, text_blocks=[
        _block(label, 68, label_center - 35, label_center + 35),
        _block("A STUDY OF ALTERNATIVE METHODS FOR", 96, first_center - 150, first_center + 150),
        _block(tail, y, center - 95, center + 95, bold),
        _block(child, 152, 260, 388),
        _block("The study compares multiple procedures using separate samples.",
               180, 108, 540, False),
    ])
    return PdfDocument(path="synthetic", pages=[page])


@pytest.mark.parametrize("center", [210, 279.9, 350.1, 420])
def test_wrapped_chapter_targets_only_displaced_title_line(center: float) -> None:
    doc = _wrapped_chapter(center=center)
    (finding,) = check_pdf_heading_level_styles(doc)
    issue = "level1_title_not_centered"
    assert finding.rule_id == "P027" and finding.details["issue_type"] == issue
    assert finding.details["inferred_level"] == "1"
    assert finding.details["bbox"] == f"{center - 95:.1f},110.0,{center + 95:.1f},122.0"
    assert "SAMPLE COLLECTION" not in str(finding)
    assert "Center" in resolve_suggested_fix_for_display("P027", issue)
    report = audit_findings_to_json_dict([finding], {"audit_type": "pdf"})
    assert report["findings"][0]["student_visible_problem"]


def test_wrapped_chapter_measures_first_line_independently() -> None:
    doc = _wrapped_chapter(first_center=258, center=306)
    (finding,) = check_pdf_heading_level_styles(doc)
    assert finding.details["issue_type"] == "level1_title_not_centered"
    assert finding.details["bbox"] == "108.0,96.0,408.0,108.0"
    assert finding.details["center_offset_pt"] == "48.0"


@pytest.mark.parametrize("doc", [
    _wrapped_chapter(center=306), _wrapped_chapter(center=324),
    _wrapped_chapter(center=280), _wrapped_chapter(center=350),
    _wrapped_chapter(child="4.1 Study Design"), _wrapped_chapter(child="General Overview"),
    _wrapped_chapter(bold=False), _wrapped_chapter(label="APPENDIX A"),
    _wrapped_chapter(tail="Ordinary prose in the next paragraph."),
    _wrapped_chapter(tail="TABLE 3.1 SAMPLE DISTRIBUTION"),
    _wrapped_chapter(y=124), _wrapped_chapter(y=96), _wrapped_chapter(label_center=200),
])
def test_chapter_centering_requires_clear_title_and_offset(doc: PdfDocument) -> None:
    assert not [f for f in check_pdf_heading_level_styles(doc)
                if f.details["issue_type"] == "level1_title_not_centered"]
