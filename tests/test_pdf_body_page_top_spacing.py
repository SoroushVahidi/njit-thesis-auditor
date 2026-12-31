"""Synthetic source and geometry controls for P016 page-top blank lines."""

from pathlib import Path

import pymupdf
import pytest

from njit_auditor.audit_runner import run_pdf_audit_full
from njit_auditor.models import AuditFinding, Severity
from njit_auditor.pdf_layout import load_pdf_layout
from njit_auditor.report_outputs import audit_findings_to_json_dict, write_markdown_report
from njit_auditor.report_view import build_report_view
from njit_auditor.rules.pdf_body_page_top_spacing import check_pdf_body_page_top_spacing

ISSUE = "blank_line_above_continuing_body_text"
PROSE = (
    "Subsequent measurements confirm the model and provide independent observations",
    "for the comparison, which uses synthetic data under repeatable conditions",
    "and provides a shorter final line for this paragraph.",
)
BODY_BASELINE = 85
BODY_PITCH = 26


def _line(page: pymupdf.Page, y: float, text: str, *, x: float = 108, font: str = "tiro") -> None:
    page.insert_text((x, y), text, fontname=font, fontsize=12)


def _document(path: Path, case: str) -> None:
    with pymupdf.open() as pdf:
        opening = pdf.new_page(width=612, height=792)
        heading = "ABSTRACT" if case == "front-matter" else "CHAPTER 1 INTRODUCTION"
        _line(opening, 85, heading, x=225, font="tibo")
        if case != "chapter-predecessor":
            previous = pdf.new_page(width=612, height=792)
            _line(previous, BODY_BASELINE + (5 if case == "baseline-drift" else 0), PROSE[0])
            _line(previous, BODY_BASELINE + BODY_PITCH, PROSE[1])
            if case == "after-figure":
                image = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 34, 52), False)
                image.clear_with(120)
                previous.insert_image(pymupdf.Rect(140, 160, 480, 680), pixmap=image)
                _line(previous, 707, "Figure 1.1 The preceding figure stays with its caption.")
            elif case not in {"short-previous", "footer-on-short-previous"}:
                _line(previous, 707 - BODY_PITCH, PROSE[1])
                _line(previous, 707, "the preceding page was filled with ordinary running prose")
            if case == "footer-on-short-previous":
                _line(previous, 709, "Department footer", x=262)
            _line(previous, 752, "2", x=320, font="tibo")
        page = pdf.new_page(width=612, height=792)
        # Write the folio first so extraction order can differ from reading order.
        _line(page, 752, "3", x=320, font="tibo")
        if case not in {"no-source-marker", "normal-top"}:
            _line(page, BODY_BASELINE + (5 if case == "misplaced-marker" else 0), " ",
                  x=200 if case == "wrong-gutter" else 108,
                  font="helv" if case == "wrong-font" else "tiro")
        start = BODY_BASELINE + (0 if case == "normal-top" else BODY_PITCH)
        if case == "less-than-one-line":
            start -= 5
        if case in {"new-heading", "caption", "references"}:
            label = {
                "new-heading": "1.2 The following section",
                "caption": "Figure 1.2 This is a synthetic caption",
                "references": "REFERENCES",
            }[case]
            _line(page, start, label, font="tibo")
            start += BODY_PITCH
        if case == "ink-in-gap":
            page.draw_line((150, 89), (480, 92), width=1)
        if case == "boxed-text":
            page.draw_rect(pymupdf.Rect(104, 104, 545, 176))
        if case == "intentional-blank-page":
            pdf.save(path)
            return
        for index, text in enumerate(PROSE):
            pitch = 32 if case == "irregular-pitch" and index == 2 else BODY_PITCH
            _line(page, start + index * pitch, text, x=130 if case == "different-column" else 108)
        if case == "table":
            _line(page, start + BODY_PITCH, "Secondary column", x=460)
        pdf.save(path)


@pytest.mark.parametrize("case", ["prose", "after-figure"])
def test_reports_only_a_confirmed_blank_line(tmp_path: Path, case: str) -> None:
    path = tmp_path / "body.pdf"
    _document(path, case)
    failures: list[str] = []
    results = run_pdf_audit_full(path, check_failures=failures)
    assert failures == []
    finding, = [item for item in results if item.details.get("issue_type") == ISSUE]
    assert (finding.rule_id, finding.page) == ("P016", 3)
    assert finding.details["blank_baseline_pt"] == "85.0"
    assert finding.details["first_text_baseline_pt"] == "111.0"
    assert finding.details["body_line_pitch_pt"] == "26.0"
    assert finding.details["bbox"].startswith("108.0,")
    assert results[-1] == finding
    assert run_pdf_audit_full(path.read_bytes()) == results


@pytest.mark.parametrize("case", [
    "normal-top", "no-source-marker", "misplaced-marker", "wrong-gutter", "wrong-font",
    "less-than-one-line", "new-heading", "caption", "references", "short-previous",
    "front-matter", "chapter-predecessor", "ink-in-gap", "intentional-blank-page",
    "irregular-pitch", "different-column", "table", "baseline-drift",
    "footer-on-short-previous", "boxed-text",
])
def test_unproven_openings_abstain(tmp_path: Path, case: str) -> None:
    path = tmp_path / "control.pdf"
    _document(path, case)
    assert check_pdf_body_page_top_spacing(load_pdf_layout(str(path))) == []


@pytest.mark.parametrize("unsupported", [
    "origin", "direction", "source", "physical-gap", "rotation", "extraction", "nonfinite",
])
def test_missing_or_inconsistent_geometry_abstains(tmp_path: Path, unsupported: str) -> None:
    path = tmp_path / "body.pdf"
    _document(path, "prose")
    document = load_pdf_layout(str(path))
    page = document.pages[-1]
    lines = (line for block in page.text_blocks for line in block.lines)
    line = min(lines, key=lambda row: row.bbox.y0)
    if unsupported == "origin":
        line.baseline_y = None
    elif unsupported == "direction":
        line.line_dir = (0, 1)
    elif unsupported == "source":
        document.path = str(tmp_path / "missing.pdf")
    elif unsupported == "physical-gap":
        page.original_page_index = 7
    elif unsupported == "rotation":
        page.page_rotation = 90
    elif unsupported == "extraction":
        page.text_extraction_unavailable = True
    elif unsupported == "nonfinite":
        line.bbox.y0 = float("nan")
    assert check_pdf_body_page_top_spacing(document) == []


def test_existing_finding_ids_survive_earlier_page_top_warning(tmp_path: Path) -> None:
    before = AuditFinding(rule_id="P016", page=2, severity=Severity.WARNING, message="Older gap")
    after = before.model_copy(update={"page": 4})
    new = before.model_copy(update={"page": 3, "details": {"issue_type": ISSUE}})
    metadata = {"audit_type": "pdf"}
    baseline = audit_findings_to_json_dict([before, after], metadata)
    candidate = audit_findings_to_json_dict([before, after, new], metadata)
    assert [row["page"] for row in candidate["findings"]] == [2, 4, 3]
    baseline_ids = {
        finding.page: finding.finding_id for finding in build_report_view(baseline).findings
    }
    view = build_report_view(candidate)
    cards = [
        (finding.page, finding.finding_id, finding.problem_number) for finding in view.findings
    ]
    assert cards == [(2, baseline_ids[2], 1), (3, "f2", 2), (4, baseline_ids[4], 3)]
    report = tmp_path / "report.md"
    write_markdown_report([before, after, new], metadata, report)
    text = report.read_text()
    assert text.index("### Problem 1") < text.index("### Problem 2") < text.index("### Problem 3")


_EARLY_BREAK = "early_break_in_continuing_paragraph"


def _paragraph_end_document(path: Path, case: str) -> None:
    with pymupdf.open() as pdf:
        chapter = pdf.new_page(width=612, height=792)
        _line(chapter, 85, "CHAPTER 1 SYNTHETIC TEST", x=235, font="tibo")
        previous = pdf.new_page(width=612, height=792)
        end = {"full": 700, "inside": 677, "outside": 679}.get(case, 672)
        for offset in [48, 24, 0]:
            _line(previous, end - offset, PROSE[1] + ("." if case == "complete" else ""))
        if case == "graphic":
            previous.draw_rect(pymupdf.Rect(130, 688, 530, 710))
        _line(previous, 752, "1", x=320, font="tibo")
        page = pdf.new_page(width=612, height=792)
        _line(page, 85, PROSE[0] if case == "new" else PROSE[1],
              x=138 if case == "indent" else 108)
        _line(page, 109 if case != "pitch" else 114,
              PROSE[2] if case != "unfinished" else PROSE[2][:-1])
        number = "1.1" if case == "section" else "1.1.2"
        _line(page, 154, number, font="tibo")
        _line(page, 154, "Further examples", x=149, font="tibo")
        pdf.save(path)


def test_early_break_leaves_final_prose_pair_before_a_new_heading(tmp_path: Path) -> None:
    path = tmp_path / "paragraph.pdf"
    _paragraph_end_document(path, "early")
    (finding,) = check_pdf_body_page_top_spacing(load_pdf_layout(str(path)))
    assert finding.page == 2 and finding.rule_id == "P016"
    assert finding.details["issue_type"] == _EARLY_BREAK
    assert finding.details["body_line_pitch_pt"] == "24.0"
    assert finding.details["bbox"].startswith("108.0,")
    assert check_pdf_body_page_top_spacing(load_pdf_layout(path.read_bytes())) == [finding]


@pytest.mark.parametrize("case", [
    "full", "new", "complete", "graphic", "indent", "pitch", "unfinished", "section", "outside",
])
def test_early_break_requires_clear_space_and_continuation(tmp_path: Path, case: str) -> None:
    path = tmp_path / "break-control.pdf"
    _paragraph_end_document(path, case)
    assert not check_pdf_body_page_top_spacing(load_pdf_layout(str(path)))


def test_projected_line_descent_inside_existing_margin_allowance(tmp_path: Path) -> None:
    path = tmp_path / "descent.pdf"
    _paragraph_end_document(path, "inside")
    (finding,) = check_pdf_body_page_top_spacing(load_pdf_layout(str(path)))
    assert finding.details["issue_type"] == _EARLY_BREAK


def _block_opening(case: str) -> bytes:
    with pymupdf.open() as pdf:
        chapter = pdf.new_page(width=612, height=792)
        _line(chapter, 85, "CHAPTER 1 INTRODUCTION", x=222, font="tibo")
        if case != "no-peer":
            peer = pdf.new_page(width=612, height=792)
            for i, text in enumerate(PROSE):
                _line(peer, 83 + i * BODY_PITCH, text)
        page = pdf.new_page(width=612, height=792)
        if case != "missing-marker":
            _line(page, 83 if case != "wrong-baseline" else 90, " ",
                  x=324 if case == "center-marker" else 200 if case == "wrong-column" else 108,
                  font="tibo" if case != "wrong-font" else "helv")
        first = 109
        if case == "two-markers":
            _line(page, 112, " ", font="tibo")
            first = 125
        if case == "ink":
            page.draw_line((100, 89), (410, 89), width=1)
        if case in {"paragraph", "one-marker-prose"}:
            if case == "paragraph":
                _line(page, 96, " ", font="tibo")
            first = 117
            _line(page, first, PROSE[0], x=144)
        elif case in {"table", "wrapped-table", "detached-table", "unequal-rules", "late-table"}:
            _line(page, first, "Table 1.1 Example Measurements", font="tibo")
            if case == "wrapped-table":
                first += BODY_PITCH // 2
                _line(page, first, "for the Second Sample")
            if case != "detached-table":
                rule = first + (40 if case == "late-table" else 20)
                page.draw_line((108, rule), (540, rule))
                _line(page, rule + 18, "First group")
                _line(page, rule + 18, "Second group", x=300)
                edge = 400 if case == "unequal-rules" else 540
                page.draw_line((108, rule + 27), (edge, rule + 27))
                first = rule + 27
        elif case == "wrapped":
            _line(page, first, "1.2.1 A detailed study of methods for", font="tibo")
            _line(page, first + 13, "collection and analysis", font="tibo")
            first += 13
        else:
            label = {
                "chapter": "CHAPTER 2",
                "references": "REFERENCES",
                "caption": "Figure 1.1 An illustration.",
                "unnumbered": "Study Design",
            }.get(case, "1.2 Study Design")
            _line(page, first, label, x=280, font="tiro" if case == "plain" else "tibo")
        for i, text in enumerate(PROSE):
            _line(page, first + (i + 1) * (30 if case == "wrong-pitch" else BODY_PITCH), text)
        return pdf.tobytes()


@pytest.mark.parametrize("case", [
    "section", "wrapped", "center-marker", "two-markers", "table", "wrapped-table", "paragraph",
])
def test_explicit_blank_before_body_block(case: str) -> None:
    layout = load_pdf_layout(_block_opening(case))
    (finding,) = check_pdf_body_page_top_spacing(layout)
    assert finding.rule_id == "P016" and finding.page == 3
    assert finding.details["issue_type"] == "blank_line_above_body_block"
    assert finding.details["blank_baseline_pt"] == "83.0"
    assert finding.details["body_line_pitch_pt"] == "26.0"
    assert "Study Design" not in str(finding)
    old = AuditFinding(rule_id="P016", page=4, severity=Severity.WARNING, message="Other gap")
    report = audit_findings_to_json_dict([finding, old], {"audit_type": "pdf"})
    assert [row["page"] for row in report["findings"]] == [4, 3]
    assert report["findings"][1]["student_visible_problem"]


@pytest.mark.parametrize("case", [
    "no-peer", "missing-marker", "wrong-column", "wrong-baseline", "wrong-font",
    "ink", "one-marker-prose", "detached-table", "chapter", "references", "caption",
    "unnumbered", "plain", "wrong-pitch", "unequal-rules", "late-table",
])
def test_body_block_requires_source_and_page_evidence(case: str) -> None:
    assert check_pdf_body_page_top_spacing(load_pdf_layout(_block_opening(case))) == []


@pytest.mark.parametrize("case", ["rotation", "missing-page", "ambiguous", "different-size"])
def test_body_block_requires_unambiguous_physical_reference(case: str) -> None:
    doc = load_pdf_layout(_block_opening("section"))
    if case == "rotation":
        doc.pages[2].page_rotation = 90
    elif case == "missing-page":
        doc.pages[2].original_page_index = 5
    elif case == "different-size":
        doc.pages[1].width += 10
    else:
        peer = doc.pages[1].model_copy(deep=True)
        for block in peer.text_blocks:
            for line in block.lines:
                if line.baseline_y is not None:
                    line.baseline_y -= 2
                for span in line.spans:
                    if span.baseline_y is not None:
                        span.baseline_y -= 2
        peer.page_number = 4
        doc.pages.append(peer)
    assert check_pdf_body_page_top_spacing(doc) == []


@pytest.mark.parametrize("case", ["paragraph", "flush", "continuation", "pitch", "bold"])
def test_early_break_before_indented_body_paragraph(tmp_path: Path, case: str) -> None:
    path = tmp_path / "paragraph.pdf"
    _paragraph_end_document(path, "early")
    with pymupdf.open(path) as pdf:
        pdf.delete_page(2)
        page = pdf.new_page(width=612, height=792)
        _line(page, 85, PROSE[1])
        _line(page, 109, PROSE[2])
        _line(page, 133, PROSE[1] if case == "continuation" else PROSE[0],
              x=108 if case == "flush" else 144, font="tibo" if case == "bold" else "tiro")
        _line(page, 157 if case != "pitch" else 161, PROSE[1])
        _line(page, 181, PROSE[2])
        model = load_pdf_layout(pdf.tobytes())
    found = check_pdf_body_page_top_spacing(model)
    if case == "paragraph":
        (warning,) = found
        assert warning.page == 2 and warning.details["issue_type"] == _EARLY_BREAK
        assert warning.details["body_line_pitch_pt"] == "24.0"
    else:
        assert found == []
