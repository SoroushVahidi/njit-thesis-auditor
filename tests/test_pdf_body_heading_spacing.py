"""Privacy-safe geometry cases for wrapped numbered body headings."""

from __future__ import annotations

from pathlib import Path

import pymupdf
import pytest

from njit_auditor.pdf_models import (
    BBox,
    PdfDocument,
    PdfGraphicBlock,
    PdfPage,
    PdfTextBlock,
    PdfTextLine,
    PdfTextSpan,
)
from njit_auditor.polished_comments import resolve_suggested_fix_for_display
from njit_auditor.report_outputs import audit_findings_to_json_dict
from njit_auditor.rules.pdf_body_heading_spacing import check_pdf_body_heading_spacing


def _line(
    text: str, x0: float, x1: float, y0: float, *, size: float = 12,
    font: str = "TestBold", bold: bool = True,
) -> PdfTextLine:
    bbox = BBox(x0=x0, y0=y0, x1=x1, y1=y0 + size)
    return PdfTextLine(
        text=text, bbox=bbox,
        spans=[PdfTextSpan(text=text, bbox=bbox, size=size, font=font, bold=bold)],
    )


def _block(*lines: PdfTextLine) -> PdfTextBlock:
    return PdfTextBlock(
        lines=list(lines), text="\n".join(line.text for line in lines),
        bbox=BBox(
            x0=min(line.bbox.x0 for line in lines),
            y0=min(line.bbox.y0 for line in lines),
            x1=max(line.bbox.x1 for line in lines),
            y1=max(line.bbox.y1 for line in lines),
        ),
    )


def _document(
    *, pitch: float = 24, continuation: str = "final words", split_blocks: bool = True,
    first_right: float = 540, second_x: float = 149, second_font: str = "TestBold",
    second_size: float = 12, second_bold: bool = True, second_y: float | None = None,
    second_right: float = 255, section: str = "body", heading_number: str = "2.3.5",
    body_pitch: float = 24, body_font: str = "TestRegular", body_size: float = 12,
    heading_size: float = 12,
) -> PdfDocument:
    chapter = _line("CHAPTER 1 INTRODUCTION", 190, 420, 70)
    number = _line(heading_number, 108, 137, 110, size=heading_size)
    title = _line(
        "Synthetic heading extends across the page edge", 149, first_right, 110,
        size=heading_size,
    )
    next_line = _line(
        continuation, second_x, second_right,
        110 + pitch if second_y is None else second_y,
        size=second_size, font=second_font, bold=second_bold,
    )
    prose = [
        _line(
            f"Synthetic prose line {i} has enough words for pitch calibration.",
            108, 540, 200 + i * body_pitch,
            size=body_size, font=body_font, bold=False,
        )
        for i in range(7)
    ]
    heading_blocks = (
        [_block(number, title, next_line)] if not split_blocks
        else [_block(number, title), _block(next_line)]
    )
    blocks = [_block(chapter), *heading_blocks, _block(*prose)]
    if section != "body":
        marker = {
            "toc": "TABLE OF CONTENTS", "lot": "LIST OF TABLES",
            "lof": "LIST OF FIGURES", "references": "REFERENCES",
        }[section]
        blocks.insert(0, _block(_line(marker, 200, 410, 45)))
    page = PdfPage(page_number=1, width=612, height=792, text_blocks=blocks)
    return PdfDocument(path="synthetic.pdf", pages=[page])


def test_double_spaced_wrap_highlight_and_remediation() -> None:
    findings = check_pdf_body_heading_spacing(_document())
    assert len(findings) == 1
    finding = findings[0]
    assert finding.rule_id == "P023"
    assert finding.details["issue_type"] == "multiline_body_heading_not_single_spaced"
    assert finding.details["bbox"] == "149.0,110.0,540.0,146.0"
    fix = resolve_suggested_fix_for_display("P023", finding.details["issue_type"])
    assert "Single-space the wrapped lines within this heading" in fix
    assert "heading and the body paragraph" in fix
    exported = audit_findings_to_json_dict(findings, {"audit_type": "pdf"})
    assert exported["findings"][0]["student_visible_problem"] is True


@pytest.mark.parametrize("split_blocks", [False, True])
def test_correct_single_spaced_wrap_in_either_block_arrangement(split_blocks: bool) -> None:
    assert check_pdf_body_heading_spacing(_document(pitch=14, split_blocks=split_blocks)) == []


def test_double_spaced_wrap_in_same_block() -> None:
    assert len(check_pdf_body_heading_spacing(_document(split_blocks=False))) == 1


def test_single_line_heading_and_following_double_spaced_body() -> None:
    doc = _document(continuation="Synthetic body text follows the heading.", second_bold=False)
    assert check_pdf_body_heading_spacing(doc) == []


def test_distinct_consecutive_numbered_headings() -> None:
    doc = _document(continuation="2.3.6 Another separate heading")
    assert check_pdf_body_heading_spacing(doc) == []


def test_heading_followed_by_subtitle_abstains() -> None:
    assert check_pdf_body_heading_spacing(_document(first_right=355)) == []


@pytest.mark.parametrize("change", [
    {"second_font": "OtherBold"}, {"second_size": 14}, {"second_x": 108},
    {"second_y": 142}, {"body_pitch": 18},
])
def test_mixed_style_or_ambiguous_geometry_abstains(change: dict[str, object]) -> None:
    assert check_pdf_body_heading_spacing(_document(**change)) == []  # type: ignore[arg-type]


@pytest.mark.parametrize("section", ["toc", "lot", "lof", "references"])
def test_non_body_section_abstains(section: str) -> None:
    assert check_pdf_body_heading_spacing(_document(section=section)) == []


def test_caption_after_heading_abstains() -> None:
    doc = _document(continuation="Figure 2.4 Synthetic caption")
    assert check_pdf_body_heading_spacing(doc) == []


def test_mixed_body_font_still_uses_page_pitch() -> None:
    assert len(check_pdf_body_heading_spacing(_document(body_font="OtherRegular"))) == 1


def test_larger_heading_font_uses_font_normalized_page_pitch() -> None:
    doc = _document(heading_size=14, second_size=14, pitch=28)
    assert len(check_pdf_body_heading_spacing(doc)) == 1


def test_run_in_level_four_abstains() -> None:
    assert check_pdf_body_heading_spacing(_document(heading_number="2.3.5.1")) == []


def test_single_line_heading() -> None:
    doc = _document()
    doc.pages[0].text_blocks = [
        block for block in doc.pages[0].text_blocks
        if all(line.text != "final words" for line in block.lines)
    ]
    assert check_pdf_body_heading_spacing(doc) == []


_F05_ISSUE = "blank_line_above_level_three_heading"


def _baseline_line(text: str, left: float, right: float, baseline: float, *,
                   font: str = "TestRegular", bold: bool = False) -> PdfTextLine:
    line = _line(text, left, right, baseline - 10, font=font, bold=bold)
    line.baseline_y = baseline
    return line


def _before_heading_document(
    tmp_path: Path, *, gap: float = 64.9, pitch: float = 27.6, number: str = "2.4.6",
    glued: bool = False, wrap: bool = False, completed: bool = True,
    mixed: bool = False, bold: bool = True, float_in_gap: bool = False,
    shifted_preceding: bool = False, page_start: bool = False,
    caption: bool = False, vector_in_gap: bool = False,
) -> PdfDocument:
    path = tmp_path / "heading_spacing_source.pdf"
    with pymupdf.open() as source:
        source_page = source.new_page(width=612, height=792)
        if vector_in_gap:
            source_page.draw_line((110, 275), (490, 275), width=1)
        if page_start:
            source.new_page(width=612, height=792)
        source.save(path)
    chapter = _line("CHAPTER 2 METHODOLOGY", 190, 430, 71)
    prose = [
        _baseline_line(f"Synthetic paragraph line {i} of this controlled example",
                       110 if not shifted_preceding else 190, 510, 165 + i * pitch)
        for i in range(3)
    ]
    paragraph_end = "The previous synthetic paragraph ends here" + ("." if completed else "")
    end = 165 + 3 * pitch
    prose.append(_baseline_line(paragraph_end, prose[0].bbox.x0, 344, end))
    if mixed:
        prose[-1].spans.append(PdfTextSpan(
            text="z", bbox=BBox(x0=344, y0=end-8, x1=348, y1=end),
            font="TestMath", size=8, italic=True,
        ))
    first = end + gap if not page_start else 153
    heading = _baseline_line(f"{number} Synthetic heading for spacing", 110, 359, first,
                             font="TestBold", bold=bold)
    if glued:
        left = _baseline_line(number, 110, 136, first, font="TestBold", bold=bold)
        right = _baseline_line("Synthetic heading for spacing", 142, 359, first,
                               font="TestBold", bold=bold)
        heading.spans = [*left.spans, *right.spans]
        heading.text = number + right.text
    title = [heading]
    last = first
    if wrap:
        last += 14
        title.append(_baseline_line("Wrapped end of the title", 110, 245, last,
                                    font="TestBold", bold=True))
    following = [
        _baseline_line(f"Ordinary synthetic body text following the heading row {i}",
                       110, 509, last + (i + 1)*pitch)
        for i in range(3)
    ]
    page = PdfPage(page_number=1, width=612, height=792,
                   text_blocks=[_block(chapter), _block(*prose)])
    if caption:
        page.text_blocks.insert(1, _block(_baseline_line(
            "Figure 2.6 Synthetic caption starts here", 110, 395, 165 - pitch,
        )))
    elif glued:
        page.text_blocks.insert(1, _block(_baseline_line(
            "2.4Prior section heading", 110, 395, 165 - pitch, font="TestBold", bold=True,
        )))
    if page_start:
        second = PdfPage(page_number=2, width=612, height=792,
                         text_blocks=[_block(*title), _block(*following)])
        return PdfDocument(path=str(path), pages=[page, second])
    page.text_blocks.extend((_block(*title), _block(*following)))
    if float_in_gap:
        page.graphic_blocks = [PdfGraphicBlock(
            bbox=BBox(x0=130, y0=end + 8, x1=330, y1=first - 14),
        )]
    return PdfDocument(path=str(path), pages=[page])


@pytest.mark.parametrize("wrap", [False, True])
def test_f05_detects_full_blank_pitch_before_a_real_level_three_heading(
    tmp_path: Path, wrap: bool,
) -> None:
    doc = _before_heading_document(tmp_path, glued=True, wrap=wrap, mixed=True)
    (finding,) = check_pdf_body_heading_spacing(doc)
    assert finding.rule_id == "P023" and finding.page == 1
    assert finding.details["issue_type"] == _F05_ISSUE
    assert finding.details["heading_number"] == "2.4.6"
    assert finding.details["body_pitch_pt"] == "27.6"
    assert finding.details["preceding_baseline_gap_pt"] == "64.9"
    from njit_auditor.pdf_layout import load_pdf_layout

    extracted = load_pdf_layout(Path(doc.path).read_bytes())
    memory_doc = extracted.model_copy(update={"pages": doc.pages})
    assert memory_doc.path == "" and "_source_bytes" not in memory_doc.model_dump()
    assert check_pdf_body_heading_spacing(memory_doc) == [finding]
    assert finding.details["source_feedback_id"] == "F05"
    x0, y0, x1, y1 = [float(part) for part in finding.details["bbox"].split(",")]
    assert (x0, y0, x1, y1) == (110, 302.7, 359, 328.7 if wrap else 314.7)
    assert "Remove the blank line above this level-three heading" in (
        resolve_suggested_fix_for_display("P023", _F05_ISSUE)
    )
    assert audit_findings_to_json_dict([finding], {"audit_type": "pdf"})["findings"][0][
        "student_visible_problem"
    ]


@pytest.mark.parametrize("change", [
    {"gap": 27.6}, {"gap": 47.4}, {"gap": 27.6, "wrap": True},
    {"pitch": 16}, {"number": "2.4"}, {"number": "2.4.6.1"},
    {"completed": False}, {"bold": False}, {"float_in_gap": True},
    {"shifted_preceding": True}, {"page_start": True},
    {"caption": True}, {"vector_in_gap": True},
])
def test_f05_abstains_without_a_same_page_blank_line_above_a_level_three_heading(
    tmp_path: Path, change: dict[str, object],
) -> None:
    doc = _before_heading_document(tmp_path, **change)  # type: ignore[arg-type]
    assert not [f for f in check_pdf_body_heading_spacing(doc)
                if f.details["issue_type"] == _F05_ISSUE]


def test_f05_uses_baselines_when_font_boxes_have_different_ascenders(tmp_path: Path) -> None:
    doc = _before_heading_document(tmp_path, gap=27.6)
    heading = doc.pages[0].text_blocks[2].lines[0]
    heading.bbox.y0 += 3
    assert check_pdf_body_heading_spacing(doc) == []


def test_f05_accepts_a_full_empty_baseline_at_the_boundary(tmp_path: Path) -> None:
    (finding,) = check_pdf_body_heading_spacing(_before_heading_document(tmp_path, gap=55.2))
    assert finding.details["preceding_baseline_gap_pt"] == "55.2"


def test_level_two_wrap_centered_on_title_excludes_section_number() -> None:
    doc = _document(heading_number="2.3", second_x=295, second_right=394)
    finding, = check_pdf_body_heading_spacing(doc)
    assert finding.details["bbox"] == "149.0,110.0,540.0,146.0"


def test_centered_wrap_requires_title_center_and_level_two() -> None:
    # The center of the number plus title is not the center of the title column.
    assert not check_pdf_body_heading_spacing(
        _document(heading_number="2.3", second_x=274, second_right=374)
    )
    assert not check_pdf_body_heading_spacing(_document(second_x=295, second_right=394))
    assert not check_pdf_body_heading_spacing(
        _document(heading_number="2.3", second_x=295, second_right=394, pitch=14)
    )


def _chapter_wrap(
    *, label: str = "CHAPTER 3", pitch: float = 24, right: float = 534,
    continuation: str = "UNDER VARYING CONDITIONS", offset: float = 0,
) -> PdfDocument:
    doc = _document()
    doc.pages[0].text_blocks[:-1] = [
        _block(_line(label, 284, 364, 70)),
        _block(_line("MEASURING THE PERFORMANCE OF SYNTHETIC SYSTEMS", 648 - right, right, 110)),
        _block(_line(continuation, 224 + offset, 424 + offset, 110 + pitch)),
    ]
    return doc


def test_chapter_wrap_measures_title_lines_only() -> None:
    finding, = check_pdf_body_heading_spacing(_chapter_wrap())
    assert finding.details["bbox"] == "114.0,110.0,534.0,146.0"
    assert finding.details["issue_type"] == "multiline_body_heading_not_single_spaced"


@pytest.mark.parametrize("doc", [
    _chapter_wrap(pitch=14),
    _chapter_wrap(label="CHAPTER 3 FIRST TITLE"),
    _chapter_wrap(continuation="2.1 SECOND HEADING"),
    _chapter_wrap(continuation="CHAPTER 4"),
    _chapter_wrap(continuation="Subsequent prose"),
    _chapter_wrap(offset=12),
    _chapter_wrap(right=521),
])
def test_chapter_wrap_requires_separate_label_and_matching_title(doc: PdfDocument) -> None:
    assert not check_pdf_body_heading_spacing(doc)


def test_chapter_wrap_at_existing_width_boundary() -> None:
    assert len(check_pdf_body_heading_spacing(_chapter_wrap(right=522))) == 1


def _fragmented_heading(*, last_start: float = 410, bold: bool = True) -> PdfDocument:
    doc = _document()
    block = doc.pages[0].text_blocks[1]
    block.lines[1:] = [
        _baseline_line("Synthetic title", 149, 270, 120, font="TestBold", bold=True),
        _baseline_line("with justified", 280, 400, 120, font="TestBold", bold=True),
        _baseline_line("word fragments", last_start, 540, 120, font="TestBold", bold=bold),
    ]
    return doc


def test_justified_first_line_split_into_pdf_fragments() -> None:
    (finding,) = check_pdf_body_heading_spacing(_fragmented_heading())
    assert finding.details["bbox"] == "149.0,110.0,540.0,146.0"


def test_mixed_weight_and_separate_columns_are_not_justified_titles() -> None:
    assert not check_pdf_body_heading_spacing(_fragmented_heading(bold=False))
    assert not check_pdf_body_heading_spacing(_fragmented_heading(last_start=500))


def _inline_math_page(*, body_pitch: float = 24) -> PdfDocument:
    doc = _document(body_pitch=body_pitch)
    for line in doc.pages[0].text_blocks[-1].lines:
        line.baseline_y = line.bbox.y0 + 10
        line.spans.append(PdfTextSpan(text="x", bbox=line.bbox, size=10, font="TestMath"))
    return doc


def test_inline_math_preserves_prose_baseline_evidence() -> None:
    (finding,) = check_pdf_body_heading_spacing(_inline_math_page())
    assert finding.details["body_pitch_pt"] == "24.0"


def test_inline_math_still_requires_double_spaced_prose_samples() -> None:
    assert not check_pdf_body_heading_spacing(_inline_math_page(body_pitch=14))
    doc = _inline_math_page()
    for line in doc.pages[0].text_blocks[-1].lines[4:]:
        line.baseline_y = None
    assert not check_pdf_body_heading_spacing(doc)


def _run_in_wrap(*, pitch: float = 24, ending: str = "under varying conditions.",
                 prose_bold: bool = False) -> PdfDocument:
    doc = _document(pitch=pitch, heading_number="2.3.4.1", continuation=ending)
    page = doc.pages[0]
    page.text_blocks[1] = _block(_line("2.3.4.1 Synthetic title with many parts", 149, 540, 110))
    page.text_blocks.insert(3, _block(_line(
        "The experiment begins here", 280, 535, 110 + pitch,
        bold=prose_bold, font="TestRegular",
    )))
    return doc


def test_level_four_wrap_with_same_row_prose_targets_only_title() -> None:
    (finding,) = check_pdf_body_heading_spacing(_run_in_wrap())
    assert finding.details["highlight_bboxes"].endswith("149.0,134.0,255.0,146.0")
    assert finding.details["bbox"] == "149.0,110.0,540.0,146.0"
    assert finding.details["issue_type"] == "multiline_body_heading_not_single_spaced"


def test_level_four_wrap_requires_period_and_transition_to_regular_prose() -> None:
    assert not check_pdf_body_heading_spacing(_run_in_wrap(pitch=14))
    assert not check_pdf_body_heading_spacing(_run_in_wrap(ending="without a period"))
    assert not check_pdf_body_heading_spacing(_run_in_wrap(prose_bold=True))


def _with_contents(
    doc: PdfDocument, first: str, last: str,
    *, folio: str = "1", heading: str = "TABLE OF CONTENTS",
) -> PdfDocument:
    body = doc.pages[0]
    body.page_number = 2
    body.text_blocks.append(_block(_line("1", 320, 328, 750, bold=False)))
    doc.pages.insert(0, PdfPage(
        page_number=1, width=612, height=792,
        text_blocks=[
            _block(_line(heading, 210, 438, 70)),
            _block(_line(first, 108, 510, 150, bold=False)),
            _block(_line(f"{last} ........ {folio}", 149, 540, 164, bold=False)),
        ],
    ))
    return doc


_CHAPTER_ENTRY = "3 MEASURING THE PERFORMANCE OF SYNTHETIC SYSTEMS"
_CHAPTER_END = "UNDER VARYING CONDITIONS"


def test_contents_identifies_balanced_chapter_lines_at_printed_folio() -> None:
    doc = _with_contents(_chapter_wrap(right=490), _CHAPTER_ENTRY, _CHAPTER_END)
    (finding,) = check_pdf_body_heading_spacing(doc)
    assert finding.page == 2
    assert finding.details["bbox"] == "158.0,110.0,490.0,146.0"
    assert finding.details["heading_pitch_pt"] == "24.0"


@pytest.mark.parametrize("doc", [
    _with_contents(_chapter_wrap(right=490), _CHAPTER_ENTRY, _CHAPTER_END, folio="2"),
    _with_contents(_chapter_wrap(right=490), _CHAPTER_ENTRY, _CHAPTER_END + " ELSEWHERE"),
    _with_contents(_chapter_wrap(right=490), "4 " + _CHAPTER_ENTRY[2:], _CHAPTER_END),
    _with_contents(_chapter_wrap(right=490), _CHAPTER_ENTRY, _CHAPTER_END,
                   heading="LIST OF TABLES"),
    _with_contents(_chapter_wrap(right=490, pitch=14), _CHAPTER_ENTRY, _CHAPTER_END),
    _with_contents(_chapter_wrap(right=490, offset=12), _CHAPTER_ENTRY, _CHAPTER_END),
])
def test_contents_requires_exact_entry_and_matching_layout(doc: PdfDocument) -> None:
    assert not check_pdf_body_heading_spacing(doc)


def test_contents_confirms_short_terminal_word_of_numbered_heading() -> None:
    title = "2.3.5 Synthetic heading extends across the page edge"
    doc = _document(continuation="case")
    assert not check_pdf_body_heading_spacing(doc)
    (finding,) = check_pdf_body_heading_spacing(_with_contents(doc, title, "case"))
    assert finding.details["bbox"] == "149.0,110.0,540.0,146.0"
    for change in ({"pitch": 14}, {"second_bold": False}, {"second_x": 165}):
        other = _document(continuation="case", **change)
        assert not check_pdf_body_heading_spacing(_with_contents(other, title, "case"))


def test_longer_second_chapter_line_requires_full_entry_and_printed_folio() -> None:
    doc = _chapter_wrap(right=490)
    doc.pages[0].text_blocks[2] = _block(_line(_CHAPTER_END, 130, 518, 134))
    assert not check_pdf_body_heading_spacing(doc)
    _with_contents(doc, _CHAPTER_ENTRY, _CHAPTER_END)
    (finding,) = check_pdf_body_heading_spacing(doc)
    assert finding.details["bbox"] == "130.0,110.0,518.0,146.0"
    doc.pages[1].text_blocks.pop()
    assert not check_pdf_body_heading_spacing(doc)


def _sparse_heading(
    *, variable_font: str = "", listed: bool = True, pitch: float = 24,
    local_pitch: float = 24, next_pitch: float = 24, next_font: str = "TestRegular",
) -> PdfDocument:
    doc = _document(heading_number="2.3", pitch=pitch, second_x=295, second_right=394)
    page = doc.pages[0]
    title = page.text_blocks[1].lines[1]
    if variable_font:
        title.text = "x " + title.text
        title.spans.insert(0, _line("x", 149, 155, 110, font=variable_font, bold=False).spans[0])
    page.text_blocks[-1] = _block(*[
        _baseline_line("Synthetic body text with a measured baseline.", 108, 540,
                       120 + pitch + 24 + i * local_pitch)
        for i in range(2)
    ])
    for block in page.text_blocks[1:3]:
        for line in block.lines:
            line.baseline_y = line.bbox.y0 + 10
    _with_contents(doc, "2.3 " + title.text, "final words" if listed else "different words")
    doc.pages.append(PdfPage(page_number=3, width=612, height=792, text_blocks=[_block(*[
        _baseline_line("Synthetic ordinary body prose continues here.", 108, 540,
                       180 + i * next_pitch, font=next_font)
        for i in range(6)
    ])]))
    return doc


@pytest.mark.parametrize("variable_font", ["", "CMMI12"])
def test_listed_wrap_with_local_prose_pair_and_matching_next_page(variable_font: str) -> None:
    (finding,) = check_pdf_body_heading_spacing(_sparse_heading(variable_font=variable_font))
    assert finding.page == 2
    assert finding.details["heading_pitch_pt"] == finding.details["body_pitch_pt"] == "24.0"


@pytest.mark.parametrize("doc", [
    _sparse_heading(listed=False),
    _sparse_heading(variable_font="TestRegular"),
    _sparse_heading(pitch=14),
    _sparse_heading(local_pitch=14),
    _sparse_heading(next_pitch=14),
    _sparse_heading(next_font="DifferentRegular"),
    _sparse_heading(local_pitch=25.51),
])
def test_sparse_page_needs_local_and_adjacent_pitch_and_style(doc: PdfDocument) -> None:
    assert not check_pdf_body_heading_spacing(doc)


def test_sparse_page_requires_immediate_prose_and_full_adjacent_calibration() -> None:
    doc = _sparse_heading(local_pitch=25.5)
    assert len(check_pdf_body_heading_spacing(doc)) == 1
    doc.pages[-1].text_blocks[0].lines[4:] = []
    assert not check_pdf_body_heading_spacing(doc)
    doc = _sparse_heading()
    doc.pages[1].text_blocks[3].lines[0].text = "Figure 2.1 Synthetic caption that is long enough"
    assert not check_pdf_body_heading_spacing(doc)


def _short_paragraph_end(
    tmp_path: Path, *, last: str = "conditions.", gap: float = 82.8, pitch: float = 27.6,
    previous_right: float = 510, font: str = "TestRegular", wrap: bool = True,
) -> PdfDocument:
    doc = _before_heading_document(tmp_path, gap=gap, wrap=wrap)
    block = doc.pages[0].text_blocks[1]
    block.lines.insert(0, _baseline_line(
        "Earlier ordinary synthetic prose in this paragraph", 110, 510, 137.4,
    ))
    block.lines[-2] = _baseline_line(
        "The text of the paragraph continues under these", 110, previous_right, 220.2,
    )
    block.lines[-1] = _baseline_line(last, 110, 163, 220.2 + pitch, font=font)
    return doc


def test_one_terminal_word_completes_prose_before_level_three_gap(tmp_path: Path) -> None:
    (finding,) = check_pdf_body_heading_spacing(_short_paragraph_end(tmp_path))
    assert finding.details["issue_type"] == _F05_ISSUE
    assert finding.details["preceding_baseline_gap_pt"] == "82.8"
    assert finding.details["body_pitch_pt"] == "27.6"


@pytest.mark.parametrize("change", [
    {"last": "Conditions."}, {"last": "unfinished"}, {"pitch": 14},
    {"font": "OtherRegular"}, {"previous_right": 345}, {"gap": 27.6},
])
def test_terminal_word_does_not_establish_prose_on_its_own(
    tmp_path: Path, change: dict[str, object],
) -> None:
    assert not check_pdf_body_heading_spacing(_short_paragraph_end(tmp_path, **change))


def test_terminal_word_preserves_preceding_gap_boundary(tmp_path: Path) -> None:
    assert not check_pdf_body_heading_spacing(_short_paragraph_end(tmp_path, gap=55.1))
    assert len(check_pdf_body_heading_spacing(_short_paragraph_end(tmp_path, gap=55.2))) == 1
