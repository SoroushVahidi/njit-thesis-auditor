"""Compose a complete annotated thesis and its student-facing problem report.

The caller supplies the already-normalized, numbered web findings and boxes
obtained through the existing highlight-targeting path. This module only lays
out a PDF; it never interprets detector details or changes finding policy.
"""

from __future__ import annotations

import io
import os
import re
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from functools import lru_cache
from html import escape
from itertools import groupby
from pathlib import Path
from threading import Lock
from typing import Any

import pymupdf as fitz
from reportlab.lib import colors
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer

from njit_auditor.coverage_disclosure import (
    COVERAGE_AREAS,
    COVERAGE_HEADING,
    COVERAGE_INTRO,
    coverage_text_lines,
)
from njit_auditor.incomplete_audit import INCOMPLETE_AUDIT_TITLE, incomplete_audit_notice
from njit_auditor.issue_type_explanations import (
    has_curated_issue_type_title,
    humanize_issue_type,
    issue_type_title,
)
from njit_auditor.pdf_highlight import (
    BoxesByPage,
    HighlightBox,
    build_highlighted_pdf,
    clip_box_to_page,
    page_box_space,
)
from njit_auditor.report_outputs import public_display_rule_id
from njit_auditor.report_text import _detruncate_fix_text
from njit_auditor.report_view import SORT_MODE_PAGE, sort_findings
from njit_auditor.resource_paths import resource_path
from njit_auditor.student_cards import (
    CONFIDENCE_NOTE,
    finding_check_lines,
    plain_student_text,
    student_card_fields,
    student_fix,
)


@dataclass(frozen=True)
class CombinedReportResult:
    total_visible_findings: int
    highlighted_findings: int
    unhighlighted_page_findings: int
    document_level_findings: int
    highlight_boxes_drawn: int
    pages_with_highlights: int
    thesis_pages: int
    report_pages: int
    markers_drawn: int


def ordered_student_findings(findings: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    """Keep canonical problem numbers, sorting stably by physical PDF page."""
    return sort_findings(findings, SORT_MODE_PAGE)


def _field(finding: Mapping[str, Any], key: str) -> str:
    return str(finding.get(key) or "").strip()


def _public_rule(finding: Mapping[str, Any]) -> str:
    return public_display_rule_id(
        _field(finding, "public_rule_reference_id") or _field(finding, "rule_id")
    )


def _title(finding: Mapping[str, Any]) -> str:
    rule_id = _field(finding, "rule_id")
    issue_type = _field(finding, "issue_type")
    if has_curated_issue_type_title(rule_id, issue_type):
        return issue_type_title(rule_id, issue_type)
    return (
        humanize_issue_type(issue_type)
        or _field(finding, "issue_type_label")
        or "Formatting problem"
    )


def _fix(finding: Mapping[str, Any]) -> str:
    if _field(finding, "rule_id") == "P011":
        return student_fix(finding)
    details = finding.get("details")
    return _detruncate_fix_text(
        _field(finding, "rule_id"),
        student_fix(finding),
        details if isinstance(details, Mapping) else None,
    )


def _detection(finding: Mapping[str, Any]) -> str:
    if _field(finding, "rule_id") == "P011":
        return str(student_card_fields(finding)["student_summary"])
    return plain_student_text(_field(finding, "polished_comment"))


def _check_lines(finding: Mapping[str, Any]) -> list[str]:
    return finding_check_lines(student_card_fields(finding))


def _technical_lines(finding: Mapping[str, Any]) -> list[str]:
    fields = student_card_fields(finding)
    lines = [f"{label}: {value}" for label, value in fields["technical_details"]]
    if _field(finding, "rule_id") != "P011" and _field(finding, "detailed_explanation"):
        lines.append(_field(finding, "detailed_explanation"))
    return lines


def render_student_report_text(
    findings: Sequence[Mapping[str, Any]],
    *,
    file_name: str,
    manuscript_page_labels: Mapping[int, str] | None = None,
    failed_check_count: int = 0,
) -> str:
    """Text download using the same web problem identities and wording as the PDF."""
    labels = manuscript_page_labels or {}
    ordered = ordered_student_findings(findings)
    lines = [
        "NJIT THESIS/DISSERTATION FORMATTING AUDIT",
        "Findings to check",
        f"File: {file_name}",
        "",
    ]
    notice = incomplete_audit_notice(failed_check_count)
    if notice:
        lines.extend([INCOMPLETE_AUDIT_TITLE.upper(), notice, ""])
    if not ordered:
        lines.append("No formatting problems were detected by the implemented checks.")
        lines.append("")
    lines.append(CONFIDENCE_NOTE)
    lines.extend(coverage_text_lines())
    current_page: int | None = None
    doc_heading = False
    for finding in ordered:
        page = finding.get("page")
        if page is None and not doc_heading:
            lines.extend(["", "DOCUMENT-LEVEL FINDINGS", ""])
            doc_heading = True
        elif page is not None and page != current_page:
            current_page = int(page)
            lines.extend(["", f"PDF PAGE {current_page}"])
            if labels.get(current_page):
                lines.append(f"Manuscript page: {labels[current_page]}")
            lines.append("")
        lines.append(
            f"Problem #{finding['problem_number']} — {_public_rule(finding)} — {_title(finding)}"
        )
        if _field(finding, "location_label"):
            lines.append(f"Location: {_field(finding, 'location_label')}")
        lines.append(f"What was detected: {_detection(finding)}")
        if _fix(finding):
            lines.append(f"What to check: {_fix(finding)}")
        if _field(finding, "confidence_label"):
            lines.append(f"Confidence: {_field(finding, 'confidence_label')}")
        lines.extend(_check_lines(finding))
        if _technical_lines(finding):
            lines.append("Technical details:")
            lines.extend(_technical_lines(finding))
        if page is not None and not finding.get(
            "_combined_has_highlight", finding.get("has_highlight", False)
        ):
            lines.append("Exact visual highlight unavailable.")
            if _field(finding, "no_highlight_reason"):
                lines.append(_field(finding, "no_highlight_reason"))
        lines.append(f"Public rule reference: {_public_rule(finding)}")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def _styles() -> dict[str, ParagraphStyle]:
    base = getSampleStyleSheet()
    # ReportLab's built-in font handles ASCII reliably. A system DejaVu font
    # supports manuscript titles, names, and comments containing Unicode.
    font_name = "Helvetica"
    for candidate in (
        resource_path("assets", "fonts", "DejaVuSans.ttf"),
        Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"),
        Path("/usr/local/share/fonts/DejaVuSans.ttf"),
    ):
        if candidate.exists():
            if "StudentDejaVu" not in pdfmetrics.getRegisteredFontNames():
                pdfmetrics.registerFont(TTFont("StudentDejaVu", str(candidate)))
            font_name = "StudentDejaVu"
            break
    return {
        "title": ParagraphStyle(
            "StudentTitle",
            parent=base["Title"],
            fontName=font_name,
            fontSize=17,
            leading=23,
            textColor=colors.HexColor("#12365a"),
            spaceAfter=12,
        ),
        "subtitle": ParagraphStyle(
            "StudentSubtitle",
            parent=base["Heading2"],
            fontName=font_name,
            fontSize=12,
            leading=17,
            textColor=colors.HexColor("#12365a"),
            spaceBefore=16,
            spaceAfter=7,
        ),
        "problem": ParagraphStyle(
            "StudentProblem",
            parent=base["Heading3"],
            fontName=font_name,
            fontSize=10.5,
            leading=15,
            textColor=colors.HexColor("#12365a"),
            spaceBefore=12,
            spaceAfter=6,
        ),
        "body": ParagraphStyle(
            "StudentBody",
            parent=base["BodyText"],
            fontName=font_name,
            fontSize=9,
            leading=14,
            spaceAfter=6,
            splitLongWords=True,
        ),
        "coverage": ParagraphStyle(
            "StudentCoverage",
            parent=base["BodyText"],
            fontName=font_name,
            fontSize=8,
            leading=10.5,
            spaceAfter=3,
            splitLongWords=True,
        ),
        "small": ParagraphStyle(
            "StudentSmall",
            parent=base["BodyText"],
            fontName=font_name,
            fontSize=8,
            leading=12,
            textColor=colors.HexColor("#4b5563"),
            spaceAfter=6,
            splitLongWords=True,
        ),
    }


def _p(text: str, style: ParagraphStyle) -> Paragraph:
    return Paragraph(escape(text).replace("\n", "<br/>"), style)


def _report_page_footer(canvas: Any, document: Any) -> None:
    canvas.setStrokeColor(colors.HexColor("#d1d9e2"))
    canvas.line(54, 38, 558, 38)
    canvas.setFont("Helvetica", 8)
    canvas.setFillColor(colors.HexColor("#4b5563"))
    canvas.drawRightString(558, 25, f"Findings to check  |  Report page {document.page}")


_COMMENTS_FONT_LOCK = Lock()


@lru_cache(maxsize=1)
def _comments_fonts() -> tuple[TTFont, TTFont]:
    # Both fonts ship with the application or PyMuPDF.
    with _COMMENTS_FONT_LOCK:
        if "CommentsPrimary" not in pdfmetrics.getRegisteredFontNames():
            primary = TTFont(
                "CommentsPrimary", str(resource_path("assets", "fonts", "DejaVuSans.ttf"))
            )
            cjk = TTFont("CommentsCJK", io.BytesIO(fitz.Font("cjk").buffer))
            pdfmetrics.registerFont(primary)
            pdfmetrics.registerFont(cjk)
        return pdfmetrics.getFont("CommentsPrimary"), pdfmetrics.getFont("CommentsCJK")


def _comments_paragraph(text: str, style: ParagraphStyle) -> Paragraph:
    primary, cjk = _comments_fonts()

    def font(char: str) -> str:
        if ord(char) not in primary.face.charToGlyph and ord(char) in cjk.face.charToGlyph:
            return "CommentsCJK"
        return "CommentsPrimary"

    runs = []
    for name, chars in groupby(text, font):
        plain = escape("".join(chars)).replace("\n", "<br/>")
        runs.append(f'<font name="{name}">{plain}</font>')
    return Paragraph("".join(runs), style)


def _fix_comments_cmaps(pdf: fitz.Document) -> None:
    """Fix ReportLab's supplementary-plane mappings within the comments file."""
    for xref in range(1, pdf.xref_length()):
        kind, value = pdf.xref_get_key(xref, "ToUnicode")
        if kind != "xref":
            continue
        stream_ref = int(value.split()[0])
        cmap = pdf.xref_stream(stream_ref)
        fixed = re.sub(
            rb"(<[0-9A-Fa-f]+>\s*)<([0-9A-Fa-f]{5,6})>",
            lambda match: match[1] + b"<" + (
                chr(int(match[2], 16)).encode("utf-16-be").hex().upper().encode("ascii")
            ) + b">",
            cmap,
        )
        if fixed != cmap:
            pdf.update_stream(stream_ref, fixed)


def _report_pdf(
    findings: Sequence[Mapping[str, Any]],
    *,
    file_name: str | None,
    labels: Mapping[int, str],
    failed_check_count: int = 0,
    other_evidence_pages: Sequence[int] = (),
) -> bytes:
    comments_only = file_name is None
    styles = _styles()
    paragraph = _comments_paragraph if comments_only else _p
    if comments_only:
        for style in styles.values():
            style.fontName = "CommentsPrimary"
        styles["body"].fontSize = 11
        styles["body"].leading = 16
        styles["small"].fontSize = 9
        styles["small"].leading = 13
        styles["subtitle"].keepWithNext = True
        styles["problem"].keepWithNext = True
    buffer = io.BytesIO()
    doc = SimpleDocTemplate(
        buffer,
        pagesize=(612, 792),
        leftMargin=54,
        rightMargin=54,
        topMargin=50,
        bottomMargin=50,
        title="NJIT Formatting Comments" if comments_only else "NJIT Findings to check",
        author="NJIT Thesis Auditor",
    )
    story: list[Any] = [
        paragraph("NJIT Thesis/Dissertation Formatting Audit", styles["title"]),
        paragraph("Comments" if comments_only else "Findings to check", styles["subtitle"]),
    ]
    if comments_only:
        story.append(paragraph(
            "Comments are listed in document order. Problem numbers match the audit results "
            "and the Complete PDF Report. PDF page numbers refer to the original upload.",
            styles["body"],
        ))
    else:
        story.extend([
            paragraph(f"File: {file_name}", styles["body"]),
            paragraph(
                "The preceding pages contain your thesis with possible formatting issues "
                "highlighted where an exact location was available. The problems below are "
                "listed in document order. Problem numbers correspond to numbered highlights "
                "when shown.",
                styles["body"],
            ),
        ])
    notice = incomplete_audit_notice(failed_check_count)
    if notice:
        story.append(paragraph(INCOMPLETE_AUDIT_TITLE, styles["subtitle"]))
        story.append(paragraph(notice, styles["body"]))
    pages = {int(f["page"]) for f in findings if f.get("page") is not None}
    pages.update(other_evidence_pages)
    rules = {_public_rule(f) for f in findings}
    story.append(
        paragraph(
            f"{len(findings)} problems  |  {len(pages)} pages affected  |  "
            f"{len(rules)} rules flagged",
            styles["body"],
        )
    )
    if not findings:
        story.append(
            paragraph(
                "No formatting problems were detected by the implemented checks. "
                "This automated check does not establish full compliance with NJIT requirements.",
                styles["body"],
            )
        )
    story.append(paragraph(CONFIDENCE_NOTE, styles["body"]))
    coverage: list[Any] = [paragraph(COVERAGE_HEADING, styles["subtitle"])]
    for introduction in COVERAGE_INTRO:
        coverage.append(paragraph(introduction, styles["body"]))
    for area in COVERAGE_AREAS:
        # Heading colour marks the title: the registered DejaVu font has no bold face.
        parts = [
            f'<font color="#12365a">{escape(area.title)} ({escape(area.status_label)}).</font>'
        ]
        if area.checked:
            parts.append(f"Checked: {escape(area.checked)}")
        parts.append(f"Check yourself: {escape(area.manual)}")
        coverage.append(Paragraph(" ".join(parts), styles["coverage"]))
    coverage.append(Spacer(1, 5))
    if not comments_only:
        story.extend(coverage)
    current_page: int | None = None
    doc_heading = False
    for finding in findings:
        page = finding.get("page")
        if page is None and not doc_heading:
            story.append(paragraph("DOCUMENT-LEVEL FINDINGS", styles["subtitle"]))
            doc_heading = True
        elif page is not None and page != current_page:
            current_page = int(page)
            story.append(paragraph(f"PDF PAGE {current_page}", styles["subtitle"]))
            if labels.get(current_page):
                label = paragraph(f"Manuscript page: {labels[current_page]}", styles["small"])
                if comments_only:
                    label.keepWithNext = True
                story.append(label)
        heading = (
            f"Problem #{finding['problem_number']} — {_public_rule(finding)} — {_title(finding)}"
        )
        block: list[Any] = [paragraph(heading, styles["problem"])]
        if _field(finding, "location_label"):
            block.append(paragraph(
                f"Location: {_field(finding, 'location_label')}", styles["small"]
            ))
        block.append(
            paragraph(f"What was detected: {_detection(finding)}", styles["body"])
        )
        if _fix(finding):
            block.append(paragraph(f"What to check: {_fix(finding)}", styles["body"]))
        if _field(finding, "confidence_label"):
            block.append(paragraph(
                f"Confidence: {_field(finding, 'confidence_label')}", styles["small"]
            ))
        for line in _check_lines(finding):
            block.append(paragraph(line, styles["body"]))
        if not comments_only and _technical_lines(finding):
            block.append(paragraph("Technical details:", styles["small"]))
            block.extend(paragraph(line, styles["small"]) for line in _technical_lines(finding))
        has_highlight = finding.get(
            "has_highlight" if comments_only else "_combined_has_highlight", False
        )
        if page is not None and not has_highlight:
            block.append(paragraph("Exact visual highlight unavailable.", styles["small"]))
            if _field(finding, "no_highlight_reason"):
                block.append(paragraph(_field(finding, "no_highlight_reason"), styles["small"]))
        block.append(Spacer(1, 5))
        # The heading stays with the first text line; long explanations can
        # flow naturally onto subsequent report pages.
        story.extend(block)
    if comments_only:
        story.extend(coverage)
    doc.build(story, onFirstPage=_report_page_footer, onLaterPages=_report_page_footer)
    return buffer.getvalue()


def build_comments_pdf_report(
    output_pdf: Path,
    findings: Sequence[Mapping[str, Any]],
    *,
    manuscript_page_labels: Mapping[int, str] | None = None,
    failed_check_count: int = 0,
) -> None:
    """Write only student comments to a staging file owned by the exporter."""
    ordered = ordered_student_findings(findings)
    if [int(f["problem_number"]) for f in ordered] != list(range(1, len(ordered) + 1)):
        raise ValueError("student findings must have canonical, page-ordered problem numbers")
    report = _report_pdf(
        ordered, file_name=None, labels=manuscript_page_labels or {},
        failed_check_count=failed_check_count,
    )
    with fitz.open(stream=report, filetype="pdf") as pdf:
        _fix_comments_cmaps(pdf)
        pdf.xref_set_key(pdf.pdf_catalog(), "Lang", "(en)")
        pdf.save(output_pdf, garbage=4, deflate=True)


def _marker_obstacles(page: fitz.Page) -> list[fitz.Rect]:
    """Reserve existing words and annotated targets once in displayed coordinates."""
    rotation = page.rotation_matrix
    occupied = [fitz.Rect(w[:4]) * rotation for w in page.get_text("words")]
    occupied.extend(a.rect * rotation for a in page.annots())
    return occupied


def _marker_rect(
    page: fitz.Page, box: tuple[float, float, float, float], number: int, occupied: list[fitz.Rect]
) -> fitz.Rect | None:
    """Return a free badge rect beside *box*, in displayed-page coordinates.

    *box* is in the page's unrotated space; the badge is placed relative to
    the box as the student sees it, so callers map it back with
    ``page.derotation_matrix`` before drawing.
    """
    label = f"#{number}"
    width = max(17.0, fitz.get_text_length(label, fontsize=8) + 7)
    x0, y0, x1, y1 = fitz.Rect(*box) * page.rotation_matrix
    # A short highlight can be in the middle of a sentence. If neither
    # adjacent position is free, try the nearer end of the row first.
    for y in (y0, y0 - 16, y1 + 3):
        row = [r for r in occupied if r.y0 < y + 13 and r.y1 > y]
        positions = [x0 - width - 3, x1 + 3] if y == y0 else [x0]
        if row:
            left = min(r.x0 for r in row) - width - 3
            right = max(r.x1 for r in row) + 3
            centered = (x0 + x1 - width) / 2
            positions.extend(sorted((left, right), key=lambda x: abs(x - centered)))
        for x in positions:
            rect = fitz.Rect(x, y, x + width, y + 13)
            if rect in page.rect and all(not rect.intersects(other) for other in row):
                return rect
    return None


def build_combined_student_pdf_report(
    source_pdf: Path,
    output_pdf: Path,
    findings: Sequence[Mapping[str, Any]],
    *,
    boxes_by_problem: Mapping[int, Sequence[HighlightBox | tuple[float, float, float, float]]],
    other_pages_by_problem: Mapping[int, BoxesByPage] | None = None,
    file_name: str,
    manuscript_page_labels: Mapping[int, str] | None = None,
    failed_check_count: int = 0,
) -> CombinedReportResult:
    """Atomically write the original thesis, visual marks, and appended report."""
    ordered = ordered_student_findings(findings)
    numbers = [int(f["problem_number"]) for f in ordered]
    if numbers != list(range(1, len(ordered) + 1)):
        raise ValueError("student findings must have canonical, page-ordered problem numbers")
    labels = manuscript_page_labels or {}
    output_pdf.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output_pdf.parent, prefix="student-pdf-") as temp_name:
        temp_dir = Path(temp_name)
        annotated_path = temp_dir / "annotated.pdf"
        with fitz.open(source_pdf) as source:
            thesis_pages = source.page_count
            page_sizes = [page_box_space(p) for p in source]
        selected: dict[int, list[HighlightBox]] = {}
        primary: dict[tuple[int, int], tuple[float, float, float, float]] = {}
        drawn_findings: set[int] = set()
        other_evidence_pages: set[int] = set()
        for finding in ordered:
            page_raw = finding.get("page")
            if page_raw is None:
                continue
            page = int(page_raw)
            if not 1 <= page <= thesis_pages:
                continue
            number = int(finding["problem_number"])
            targets: dict[int, Sequence[HighlightBox | tuple[float, float, float, float]]] = {
                page: boxes_by_problem.get(number, ()),
            }
            for target_page, extra_boxes in (other_pages_by_problem or {}).get(number, {}).items():
                if target_page != page:
                    targets[target_page] = extra_boxes
            for target_page, boxes in targets.items():
                if not 1 <= target_page <= thesis_pages:
                    continue
                for box in boxes:
                    clipped = clip_box_to_page(box, *page_sizes[target_page - 1])
                    if clipped is None:
                        continue
                    selected.setdefault(target_page, []).append(
                        box if isinstance(box, HighlightBox) else HighlightBox.from_tuple(box)
                    )
                    drawn_findings.add(number)
                    if target_page != page:
                        other_evidence_pages.add(target_page)
                    if getattr(box, "kind", "default") not in {"guide", "overflow_display"}:
                        primary.setdefault((number, target_page), clipped)
        highlight_result = build_highlighted_pdf(
            source_pdf, annotated_path, selected, max_boxes_per_page=None
        )
        thesis_path = annotated_path if highlight_result.has_highlight else source_pdf
        display_findings = [
            dict(f, _combined_has_highlight=int(f["problem_number"]) in drawn_findings)
            for f in ordered
        ]
        report_bytes = _report_pdf(
            display_findings,
            file_name=file_name,
            labels=labels,
            failed_check_count=failed_check_count,
            other_evidence_pages=sorted(other_evidence_pages),
        )
        markers_drawn = 0
        with (
            fitz.open(thesis_path) as thesis,
            fitz.open(stream=report_bytes, filetype="pdf") as report,
        ):
            report_page_count = report.page_count
            # Mark each evidence page with the same canonical problem number.
            occupied_by_page: dict[int, list[fitz.Rect]] = {}
            for (number, page_number), badge_box in primary.items():
                page = thesis[page_number - 1]
                if page_number not in occupied_by_page:
                    occupied_by_page[page_number] = _marker_obstacles(page)
                occupied = occupied_by_page[page_number]
                marker = _marker_rect(page, badge_box, number, occupied)
                if marker is None:
                    continue
                shape = page.new_shape()
                shape.draw_rect(marker * page.derotation_matrix)
                shape.finish(color=(0.15, 0.20, 0.45), fill=(1, 1, 1), width=0.7)
                shape.commit(overlay=True)
                page.insert_text(
                    fitz.Point(marker.x0 + 3, marker.y1 - 3) * page.derotation_matrix,
                    f"#{number}",
                    fontsize=8,
                    color=(0.15, 0.20, 0.45),
                    rotate=page.rotation,
                )
                occupied.append(marker)
                markers_drawn += 1
            with fitz.open() as combined:
                combined.insert_pdf(thesis, annots=True)
                combined.insert_pdf(report)
                combined.set_toc([[1, "Thesis", 1], [1, "Findings to check", thesis_pages + 1]])
                temp_output = temp_dir / "combined.pdf"
                combined.save(temp_output, garbage=4, deflate=True)
        os.replace(temp_output, output_pdf)
        return CombinedReportResult(
            total_visible_findings=len(ordered),
            highlighted_findings=len(drawn_findings),
            unhighlighted_page_findings=sum(
                1
                for f in ordered
                if f.get("page") is not None and int(f["problem_number"]) not in drawn_findings
            ),
            document_level_findings=sum(1 for f in ordered if f.get("page") is None),
            highlight_boxes_drawn=highlight_result.drawn_count,
            pages_with_highlights=len(highlight_result.pages_highlighted),
            thesis_pages=thesis_pages,
            report_pages=report_page_count,
            markers_drawn=markers_drawn,
        )
