"""Level 3 body and contents corrections must point at the same heading."""

import pytest

from njit_auditor.pdf_models import (
    BBox,
    PdfDocument,
    PdfPage,
    PdfTextBlock,
    PdfTextLine,
    PdfTextSpan,
)
from njit_auditor.report_outputs import audit_findings_to_json_dict
from njit_auditor.rules.pdf_heading_levels import check_pdf_heading_level_styles
from njit_auditor.rules.pdf_toc_list_formatting import check_pdf_toc_list_formatting


def _block(text: str, y: int, left: int, right: int, *, bold: bool = False) -> PdfTextBlock:
    box = BBox(x0=left, y0=y, x1=right, y1=y + 12)
    span = PdfTextSpan(text=text, size=12, font="Test", bold=bold, bbox=box)
    line = PdfTextLine(text=text, spans=[span], bbox=box)
    return PdfTextBlock(text=text, lines=[line], bbox=box)


def _document(
    *, title: str = "Model Results", listed: str | None = None, number: str = "1.2.3",
    folio: str = "2", lowercase: int = 3, uppercase: int = 0, split: bool = True,
    bold: bool = True, extra_column: bool = False, edge: int = 540, y: int = 240,
) -> PdfDocument:
    toc = PdfPage(page_number=1, width=612, height=792, text_blocks=[
        _block("TABLE OF CONTENTS", 75, 185, 425, bold=True),
        _block("CHAPTER 1 INTRODUCTION ............... 1", 150, 108, 540),
        _block("1.2 Model Design ............... 1", 178, 125, 540),
        _block(f"{listed or '1.2.3 ' + title} ............... {folio}", 206, 140, edge),
        _block("1.3 Other Methods ............... 3", 234, 125, 540),
    ])
    prose = ["results"] * lowercase + ["Results"] * uppercase
    start = PdfPage(page_number=2, width=612, height=792, text_blocks=[
        _block("CHAPTER 1 INTRODUCTION", 80, 200, 448, bold=True),
        *[_block(f"The {word} support the model.", 150 + 27 * i, 108, 480)
          for i, word in enumerate(prose)],
    ])
    blocks = (
        [_block(number, y, 108, 135, bold=True), _block(title, y, 155, 257, bold=bold)]
        if split else [_block(f"{number} {title}", y, 108, 257, bold=bold)]
    )
    if extra_column:
        blocks.append(_block("Other", y, 190, 230, bold=True))
    body = PdfPage(page_number=3, width=612, height=792, text_blocks=blocks)
    return PdfDocument(path="synthetic", pages=[toc, start, body])


@pytest.mark.parametrize("split", [True, False])
def test_matching_contents_and_body_each_have_a_local_correction(split: bool) -> None:
    doc = _document(split=split)
    toc = [f for f in check_pdf_toc_list_formatting(doc) if f.details.get("entry_level") == "3"]
    assert len(toc) == 1 and toc[0].page == 1
    (heading,) = check_pdf_heading_level_styles(doc)
    assert heading.page == 3 and heading.rule_id == "P027"
    assert heading.details["issue_type"] == "level3_sentence_case_issue"
    assert heading.details["source_q_rule_id"] == "Q051"
    assert heading.details["corrected_example"] == "1.2.3 Model results"
    assert heading.details["_title_case_ranges"] == "12,19"
    assert heading.details["bbox"] == "108.0,240.0,257.0,252.0"
    report = audit_findings_to_json_dict([heading], {"audit_type": "pdf"})
    assert report["findings"][0]["student_visible_problem"]


@pytest.mark.parametrize("doc", [
    _document(lowercase=2), _document(uppercase=2), _document(folio="3"),
    _document(number="1.2.4"), _document(listed="1.2.3 Model results"),
    _document(listed="1.2.3 Other Results"), _document(title="Model results"),
    _document(title="Model NASA"), _document(title="Model: Results"),
    _document(title="Model Markov"), _document(bold=False), _document(extra_column=True),
    _document(edge=490),
])
def test_short_heading_requires_corroborating_case_and_layout(doc: PdfDocument) -> None:
    assert not check_pdf_heading_level_styles(doc)


@pytest.mark.parametrize(("conjunction", "split"), [("and", True), ("or", False)])
def test_coordinated_title_changes_only_the_last_word(conjunction: str, split: bool) -> None:
    doc = _document(title=f"Model {conjunction} Results", split=split)
    (entry,) = [
        f for f in check_pdf_toc_list_formatting(doc) if f.details.get("entry_level") == "3"
    ]
    assert entry.details["capitalized_major_word_count"] == "1"
    (heading,) = check_pdf_heading_level_styles(doc)
    assert heading.page == 3 and heading.details["issue_type"] == "level3_sentence_case_issue"
    assert heading.details["corrected_example"] == f"1.2.3 Model {conjunction} results"
    start, end = map(int, heading.details["_title_case_ranges"].split(","))
    assert heading.details["corrected_from"][start:end] == "Results"


@pytest.mark.parametrize("doc", [
    _document(title="Model and Results", lowercase=2),
    _document(title="Model or Results", uppercase=2),
    _document(title="Design and Results"),
    _document(title="Model with Results"),
    _document(title="Model and NASA"),
    _document(title="Model and results", listed="1.2.3 Model and Results"),
    _document(title="Model and Results", listed="1.2.3 Model or Results"),
    _document(title="Model and Results", number="1.2.4"),
    _document(title="Model and Results", folio="3"),
    _document(title="Model and Results", edge=490),
    _document(title="Model and Results", bold=False),
    _document(title="Model and Results", extra_column=True),
])
def test_coordinated_heading_needs_both_prose_terms_and_exact_listing(doc: PdfDocument) -> None:
    assert not check_pdf_heading_level_styles(doc)


@pytest.mark.parametrize(("y", "expected"), [(118, 0), (119, 1), (673, 1), (674, 0)])
def test_listed_pair_respects_running_header_and_footer_zones(y: int, expected: int) -> None:
    doc = _document(title="Model and Results", y=y)
    assert len(check_pdf_heading_level_styles(doc)) == expected


def test_unlisted_long_heading_still_uses_independent_body_evidence() -> None:
    (finding,) = check_pdf_heading_level_styles(
        _document(title="Model Stability Results", folio="3", lowercase=0)
    )
    assert finding.details["corrected_example"] == "1.2.3 Model stability results"


def test_split_heading_highlight_is_only_the_second_word() -> None:
    import pymupdf

    from njit_auditor.pdf_layout import load_pdf_layout
    from njit_auditor.pdf_title_case_highlights import attach_title_case_word_highlights

    with pymupdf.open() as source:
        toc = source.new_page(width=612, height=792)
        toc.insert_text((200, 85), "TABLE OF CONTENTS")
        for index, entry in enumerate([
            "1.2.1 Other methods ........... 1",
            "1.2.2 Prior results ........... 1",
            "1.2.3 Model Results ........... 2",
            "1.2.4 Other results ........... 3",
        ]):
            toc.insert_text((140, 160 + 26 * index), entry, fontname="cour")
        start = source.new_page(width=612, height=792)
        start.insert_text((200, 85), "CHAPTER 1 INTRODUCTION")
        for y in (160, 187, 214):
            start.insert_text((108, y), "The results support the model.")
        body = source.new_page(width=612, height=792)
        body.insert_text((108, 240), "1.2.3", fontname="tibo", fontsize=12)
        body.insert_text((155, 240), "Model Results", fontname="tibo", fontsize=12)
        target = body.search_for("Results")[0]
        raw = source.tobytes()
    (heading,) = check_pdf_heading_level_styles(load_pdf_layout(raw))
    attach_title_case_word_highlights(raw, [heading])
    left, _, right, _ = map(float, heading.details["highlight_bboxes"].split(","))
    assert (left, right) == pytest.approx((target.x0, target.x1), abs=0.1)
