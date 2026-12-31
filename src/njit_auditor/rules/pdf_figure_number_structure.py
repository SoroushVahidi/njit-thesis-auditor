"""Body figure-number structure and succession checks (P088 / Ester F08).

Detects genuinely malformed body figure labels such as concatenated
``Figure 4.204.1`` (three or more numeric segments) and per-chapter duplicate or
out-of-order well-formed ``chapter.sequence`` labels.

Scope: body figure captions only (page-local detection plus bounded continuation
association, retaining the original figure anchor). List of Figures
entries, table captions, in-text cross-references, and panel letters are out of
scope. Malformed tokens can occur within a single bold caption span; this rule
flags their structure without inventing separator repairs.
"""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from dataclasses import dataclass

from njit_auditor.models import AuditFinding, Severity
from njit_auditor.pdf_models import PdfDocument, format_bbox_detail
from njit_auditor.rules.pdf_captions import (
    CAPTION_START_RE,
    CaptionLine,
    detect_caption_lines,
    normalize_caption_candidate_text,
)
from njit_auditor.rules.pdf_lof_terminal_punctuation import _owned_descriptions
from njit_auditor.rules.pdf_page_numbers import (
    detect_page_number_candidates,
    is_plausible_page_number_candidate,
)
from njit_auditor.rules.pdf_toc_alignment import (
    detect_toc_like_pages,
    extract_toc_logical_entry_lines,
)
from njit_auditor.toc_list_student_preview import sanitize_toc_list_entry_preview

RULE_ID = "P088"

_ARABIC_SEGMENT_RE = re.compile(r"^\d+$")
_MAX_WELL_FORMED_SEGMENTS = 2


@dataclass(frozen=True)
class _ParsedFigureNumber:
    caption: CaptionLine
    number_token: str
    segments: tuple[str, ...]
    arabic_parts: tuple[int, ...] | None


def _parse_figure_number(caption: CaptionLine) -> _ParsedFigureNumber | None:
    if caption.caption_type != "figure" or caption.context != "body":
        return None
    match = CAPTION_START_RE.match(normalize_caption_candidate_text(caption.raw_text))
    if match is None:
        return None
    token = match.group("number")
    segments = tuple(part for part in re.split(r"[.\-]", token) if part)
    if not segments:
        return None
    if all(_ARABIC_SEGMENT_RE.fullmatch(part) for part in segments):
        arabic = tuple(int(part) for part in segments)
    else:
        arabic = None
    return _ParsedFigureNumber(
        caption=caption,
        number_token=token,
        segments=segments,
        arabic_parts=arabic,
    )


def _reading_order(parsed: _ParsedFigureNumber) -> tuple[int, float, float]:
    box = parsed.caption.bbox
    return (
        parsed.caption.page_number,
        box.y0 if box else float("inf"),
        box.x0 if box else float("inf"),
    )


def _description_key(text: str) -> str:
    # Wrapping, leader removal and terminal punctuation can change in the list.
    return "".join(text.split()).removesuffix(".")


@dataclass(frozen=True)
class _ListFigure:
    number: str
    folio: str
    position: int


_LIST_LABEL = re.compile(r"^(?:fig(?:ure)?\.?\s+)?([1-9][0-9]*\.[1-9][0-9]*)\s+", re.I)


def _listed_figures(pdf_document: PdfDocument) -> dict[str, _ListFigure]:
    """Index unique, numbered descriptions with an independently parsed folio."""
    by_description: dict[str, list[_ListFigure]] = defaultdict(list)
    labels: Counter[str] = Counter()
    offset = 0
    for context in detect_toc_like_pages(pdf_document):
        if context.page_type != "list_of_figures":
            continue
        entries = extract_toc_logical_entry_lines(context)
        matches = [_LIST_LABEL.match(entry.cleaned_text) for entry in entries]
        labels.update(match[1] for match in matches if match)
        for index, entry, description in _owned_descriptions(entries):
            match = matches[index]
            number = match[1] if match else ""
            # The shared parser strips explicit Figure prefixes, but leaves
            # bare numbers from the number column attached to the description.
            if match and match.start(1) == 0:
                description = description[match.end():]
            by_description[_description_key(description)].append(
                _ListFigure(number, entry.page_number_token or "", offset + index)
            )
        offset += len(entries)
    return {
        key: rows[0]
        for key, rows in by_description.items()
        if len(rows) == 1 and labels[rows[0].number] == 1
    }


def _chapter_by_page(pdf_document: PdfDocument) -> dict[int, str]:
    chapter = ""
    chapters = {}
    for page in pdf_document.pages:
        first = min(
            (line for block in page.text_blocks for line in block.lines if line.text.strip()),
            key=lambda line: (line.bbox.y0, line.bbox.x0),
            default=None,
        )
        if first:
            title = first.text.strip().upper()
            if re.match(r"^(?:CHAPTER|APPENDIX|REFERENCES|BIBLIOGRAPHY)\b", title):
                match = re.fullmatch(r"CHAPTER\s+([1-9][0-9]*)", title)
                chapter = match[1] if match else ""
        chapters[page.page_number] = chapter
    return chapters


def _list_cross_checks(
    pdf_document: PdfDocument, parsed_list: list[_ParsedFigureNumber],
) -> dict[CaptionLine, str]:
    """Cite a matching list label only in a sequence seeded by a clean caption.

    Never split a malformed token to derive a repair. The list must independently
    supply the next number, and the body must show that number followed by a
    second number from the same chapter. Any break ends the confirmed run.
    """
    listed = _listed_figures(pdf_document)
    if not listed:
        return {}
    chapters = _chapter_by_page(pdf_document)
    folios: dict[int, list[str]] = defaultdict(list)
    for candidate in detect_page_number_candidates(pdf_document):
        if is_plausible_page_number_candidate(candidate):
            folios[candidate.page_number].append(candidate.text.strip())

    descriptions = Counter(_description_key(p.caption.caption_body) for p in parsed_list)
    tokens = Counter(p.number_token.replace("-", ".") for p in parsed_list)
    checks = {}
    expected: tuple[str, int] | None = None
    for parsed in sorted(parsed_list, key=_reading_order):
        caption = parsed.caption
        page = caption.page_number
        key = _description_key(caption.caption_body)
        row = listed.get(key)
        if (
            not row
            or not caption.bbox
            or descriptions[key] != 1
            or folios[page] != [row.folio]
            or not row.number.startswith(f"{chapters.get(page)}.")
        ):
            expected = None
            continue
        chapter, sequence = row.number.split(".")
        if parsed.number_token == row.number and tokens[row.number] == 1:
            # An unambiguous intact label starts or restores a sequence.
            expected = (f"{chapter}.{int(sequence) + 1}", row.position + 1)
            continue
        if (
            expected == (row.number, row.position)
            and not tokens[row.number]
            and re.fullmatch(
                rf"{re.escape(row.number)}{chapter}\.[1-9][0-9]*", parsed.number_token
            )
        ):
            checks[caption] = row.number
            expected = (f"{chapter}.{int(sequence) + 1}", row.position + 1)
        else:
            expected = None
    return checks


def _malformed_finding(parsed: _ParsedFigureNumber, listed: str) -> AuditFinding:
    caption = parsed.caption
    reference = f"Figure {listed}" if listed else "the matching entry"
    preview = sanitize_toc_list_entry_preview(
        f"Figure {parsed.number_token}"
    )
    return AuditFinding(
        rule_id=RULE_ID,
        severity=Severity.WARNING,
        page=caption.page_number,
        message=(
            f"Figure caption numbering “{parsed.number_token}” appears malformed. "
            "NJIT figure numbers use a chapter.sequence form."
        ),
        details={
            "issue_type": "figure_number_malformed",
            "page": str(caption.page_number),
            "page_type": "body",
            "section_type": "figure_caption",
            "float_type": "figure",
            "number_token": parsed.number_token,
            "segment_count": str(len(parsed.segments)),
            "bbox": format_bbox_detail(caption.bbox) if caption.bbox else "",
            "triage_tier": "high",
            "confidence": "high",
            "suggested_fix": (
                f"Check {parsed.number_token} against {reference} in the List of Figures. "
                "Verify the chapter.sequence number."
            ),
            **({"listed_figure_number": listed} if listed else {}),
            "affected_entry_preview": preview,
            "line_preview": sanitize_toc_list_entry_preview(caption.raw_text[:80]),
        },
    )


def _duplicate_finding(
    parsed: _ParsedFigureNumber,
    prior: _ParsedFigureNumber,
) -> AuditFinding:
    caption = parsed.caption
    return AuditFinding(
        rule_id=RULE_ID,
        severity=Severity.WARNING,
        page=caption.page_number,
        message=(
            f"Figure number “{parsed.number_token}” is repeated in chapter "
            f"{parsed.arabic_parts[0] if parsed.arabic_parts else '?'}. "
            "Figure numbers must be unique within each chapter."
        ),
        details={
            "issue_type": "figure_number_duplicate",
            "page": str(caption.page_number),
            "page_type": "body",
            "section_type": "figure_caption",
            "float_type": "figure",
            "number_token": parsed.number_token,
            "prior_page": str(prior.caption.page_number),
            "bbox": format_bbox_detail(caption.bbox) if caption.bbox else "",
            "triage_tier": "high",
            "confidence": "high",
            "suggested_fix": (
                f"Renumber the duplicate “Figure {parsed.number_token}” so each "
                "figure in the chapter has a unique sequence number, and update "
                "the List of Figures to match."
            ),
            "affected_entry_preview": sanitize_toc_list_entry_preview(
                f"Figure {parsed.number_token}"
            ),
        },
    )


def _out_of_order_finding(
    parsed: _ParsedFigureNumber,
    prior: _ParsedFigureNumber,
) -> AuditFinding:
    caption = parsed.caption
    return AuditFinding(
        rule_id=RULE_ID,
        severity=Severity.WARNING,
        page=caption.page_number,
        message=(
            f"Figure number “{parsed.number_token}” appears after "
            f"“{prior.number_token}” in the same chapter. Body figure numbers "
            "should increase in reading order within each chapter."
        ),
        details={
            "issue_type": "figure_number_out_of_order",
            "page": str(caption.page_number),
            "page_type": "body",
            "section_type": "figure_caption",
            "float_type": "figure",
            "number_token": parsed.number_token,
            "prior_number_token": prior.number_token,
            "prior_page": str(prior.caption.page_number),
            "bbox": format_bbox_detail(caption.bbox) if caption.bbox else "",
            "triage_tier": "review",
            "confidence": "medium",
            "suggested_fix": (
                f"Reorder or renumber so “Figure {parsed.number_token}” follows "
                f"earlier figures such as “Figure {prior.number_token}” in "
                "increasing sequence within the chapter."
            ),
            "affected_entry_preview": sanitize_toc_list_entry_preview(
                f"Figure {parsed.number_token}"
            ),
        },
    )


def _malformed_findings(
    pdf_document: PdfDocument, parsed_list: list[_ParsedFigureNumber],
) -> list[AuditFinding]:
    checks: dict[CaptionLine, str] | None = None
    findings: list[AuditFinding] = []
    for parsed in parsed_list:
        if len(parsed.segments) <= _MAX_WELL_FORMED_SEGMENTS:
            continue
        # Require arabic segments so Roman/appendix hybrids are not over-flagged.
        if parsed.arabic_parts is None:
            continue
        if checks is None:
            checks = _list_cross_checks(pdf_document, parsed_list)
        findings.append(_malformed_finding(parsed, checks.get(parsed.caption, "")))
    return findings


def _succession_findings(parsed_list: list[_ParsedFigureNumber]) -> list[AuditFinding]:
    """Flag duplicates and decreases among well-formed chapter.sequence labels."""
    by_chapter: dict[int, list[_ParsedFigureNumber]] = defaultdict(list)
    for parsed in parsed_list:
        if parsed.arabic_parts is None:
            continue
        if len(parsed.arabic_parts) != _MAX_WELL_FORMED_SEGMENTS:
            continue
        chapter, _seq = parsed.arabic_parts
        by_chapter[chapter].append(parsed)

    findings: list[AuditFinding] = []
    for chapter in sorted(by_chapter):
        seen: dict[int, _ParsedFigureNumber] = {}
        last: _ParsedFigureNumber | None = None
        # PDF blocks retain extraction order, which can differ from the
        # visible caption order used by the shared caption parser.
        ordered = sorted(by_chapter[chapter], key=_reading_order)
        for parsed in ordered:
            seq = parsed.arabic_parts[1]  # type: ignore[index]
            prior_same = seen.get(seq)
            if prior_same is not None:
                findings.append(_duplicate_finding(parsed, prior_same))
                continue
            seen[seq] = parsed
            if caption_box := parsed.caption.bbox:
                reliable_geometry = caption_box.width > 0 and caption_box.height > 0
            else:
                reliable_geometry = False
            if not reliable_geometry:
                # Duplicates do not require ordering evidence; a decrease does.
                last = None
                continue
            if (
                last is not None
                and parsed.arabic_parts is not None
                and last.arabic_parts is not None
                and parsed.arabic_parts[1] < last.arabic_parts[1]
            ):
                findings.append(_out_of_order_finding(parsed, last))
            last = parsed
    return findings


def check_pdf_figure_number_structure(pdf_document: PdfDocument) -> list[AuditFinding]:
    """Emit P088 findings for malformed or non-sequential body figure numbers."""
    from njit_auditor.rules.pdf_caption_continuations import detect_logical_caption_lines

    captions = detect_logical_caption_lines(
        pdf_document, page_captions=detect_caption_lines(pdf_document),
    )
    parsed = [
        item
        for item in (_parse_figure_number(caption) for caption in captions)
        if item is not None
    ]
    if not parsed:
        return []
    return _malformed_findings(pdf_document, parsed) + _succession_findings(parsed)
