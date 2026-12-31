"""Conservative Approval Page committee/signature-block structural check (P068).

P072 (infrastructure companion): structural localization fallback when the APPROVAL PAGE
heading is absent from the text layer. Activates only when the heading gate returns 0
matches and exactly 1 front-matter/ambiguous page has sufficient role-label phrases.
No new issue types in v1 — existing P068 types fire when checks reach the page.

Partial heuristic PDF coverage for the Approval Page structural extension of Q013:
committee role labels and signature/date blocks should be present on a detected
APPROVAL PAGE. Q015–Q020 remain manual-only and are not checked.

`approval_page_signature_blocks_sparse` reporting is retired (2026-09-21); see
`_SIGNATURE_BLOCKS_SPARSE_REPORTING_ENABLED` below and
`docs/status/r068_ester_approval_committee_spacing_followup_20260921.md`.
`approval_page_advisor_role_label_missing` is unaffected and remains active.

Uses explicit approval-page role and affiliation labels for order and blank-field checks.
Does not infer actual membership or quote committee-member names or other personal details.
"""

from __future__ import annotations

import re
from itertools import pairwise
from pathlib import Path

from njit_auditor.models import AuditFinding, Severity
from njit_auditor.pdf_layout import open_pdf_source
from njit_auditor.pdf_models import PdfDocument, PdfPage, PdfTextLine, format_bbox_detail
from njit_auditor.rules.pdf_frontmatter_heading_gate import (
    _eligible_page_numbers,
    find_gate_matches_for_heading,
)
from njit_auditor.rules.pdf_frontmatter_structure import _lines_below_heading
from njit_auditor.rules.pdf_headings import normalize_heading_text

_APPROVAL_HEADING = "APPROVAL PAGE"
_RULE_ID = "P068"

_MIN_BODY_LINES = 4
_MIN_ROLE_LABELS = 2
_MIN_LINE_CHARS = 3
_ROLE_PREFIX_CHARS = 60

# Whether `approval_page_signature_blocks_sparse` is emitted as a student-facing
# finding.
#
# RETIRED AS A REPORTING RULE (2026-09-21). Ester Flaim confirmed the Anthony,
# Praneeth, and Sebastian R068 "sparse" findings as false positives and
# explained that Approval Page committee-block layout legitimately varies with
# committee size and how many lines each entry occupies -- there is no fixed
# universal spacing/indicator-count requirement (no Q013/Q015-Q020 source text
# specifies one either). The underlying signal is also not template-reliable:
# on all three false-positive documents, the detector correctly found role
# labels (5, 5, and 6 respectively) but zero text-extractable date/signature/
# blank-line indicators at all -- evidence that real approval-page signature
# lines and date/signature labels are frequently not recognizable as isolated
# text in this way (drawn/graphical lines, missing colons, or merged into
# other lines), not that the entries are actually missing their blocks. A
# fixed indicator-count-to-role-label-count ratio cannot reliably separate
# "sparse" from "normal" across templates. The counting logic below is
# retained for compatibility/documentation and potential future re-validation;
# it no longer controls whether a finding is emitted. Do not reintroduce this
# as a decisive reporting signal without new rule authority or reviewer
# confirmation of a real R068 "sparse" true positive. See
# docs/status/r068_ester_approval_committee_spacing_followup_20260921.md.
_SIGNATURE_BLOCKS_SPARSE_REPORTING_ENABLED = False

_ADVISOR_ROLE_PHRASES: tuple[str, ...] = (
    "dissertation advisor",
    "doctoral dissertation advisor",
    "thesis advisor",
    "thesis co-advisor",
    "dissertation co-advisor",
    "major professor",
    "co-advisor",
)

_ROLE_LABEL_PHRASES: tuple[str, ...] = (
    "dissertation advisor",
    "doctoral dissertation advisor",
    "thesis advisor",
    "thesis co-advisor",
    "dissertation co-advisor",
    "committee member",
    "doctoral committee member",
    "major professor",
    "departmental graduate committee",
    "co-advisor",
)

_DATE_LABEL_RE = re.compile(r"^\s*date\s*:", re.IGNORECASE)
_SIGNATURE_LABEL_RE = re.compile(r"^\s*signature\s*:?", re.IGNORECASE)


def _normalized_line(text: str) -> str:
    return normalize_heading_text(text).lower()


def _committee_page(page: PdfPage) -> PdfPage:
    """Keep PDF whitespace-only runs between role and affiliation words locally."""
    blocks = []
    for block in page.text_blocks:
        lines = [
            line.model_copy(update={"text": line.text_with_separators})
            if line.text_with_separators else line
            for line in block.lines
        ]
        blocks.append(block.model_copy(update={"lines": lines}))
    return page.model_copy(update={"text_blocks": blocks})


def _usable_body_lines(page: PdfPage) -> list[str]:
    raw_lines = _lines_below_heading(page, _APPROVAL_HEADING)
    return [
        line
        for line in raw_lines
        if len(_normalized_line(line)) >= _MIN_LINE_CHARS
    ]


def _all_usable_lines(page: PdfPage) -> list[str]:
    """Return all usable non-empty lines from a page (no heading boundary required)."""
    return [
        line.text.strip()
        for block in page.text_blocks
        for line in block.lines
        if len(_normalized_line(line.text)) >= _MIN_LINE_CHARS
    ]


def _mostly_single_token_noise(lines: list[str]) -> bool:
    if not lines:
        return True
    single_token = sum(1 for line in lines if len(line.split()) < 2)
    return single_token > len(lines) / 2


def _phrase_in_line(line: str, phrase: str) -> bool:
    return phrase in _normalized_line(line)


def _phrase_in_prefix(line: str, phrase: str) -> bool:
    prefix = _normalized_line(line)[:_ROLE_PREFIX_CHARS]
    return phrase in prefix


def _is_role_label_line(line: str) -> bool:
    normalized = _normalized_line(line)
    if any(_phrase_in_prefix(line, phrase) for phrase in _ROLE_LABEL_PHRASES):
        return True
    if any(_phrase_in_line(line, phrase) for phrase in _ROLE_LABEL_PHRASES):
        return True
    return bool(re.search(r"\b(thesis|dissertation)\s+advisor\b", normalized))


def _advisor_role_present(lines: list[str]) -> bool:
    for line in lines:
        normalized = _normalized_line(line)
        if any(_phrase_in_line(line, phrase) for phrase in _ADVISOR_ROLE_PHRASES):
            return True
        if re.search(r"\b(thesis|dissertation)\s+advisor\b", normalized):
            return True
        if re.search(r"\bmajor\s+professor\b", normalized):
            return True
    return False


def _is_date_label(line: str) -> bool:
    normalized = _normalized_line(line)
    if _DATE_LABEL_RE.match(normalized):
        return True
    return "date:" in normalized[:20]


def _is_signature_label(line: str) -> bool:
    return bool(_SIGNATURE_LABEL_RE.match(_normalized_line(line)))


def _is_signature_blank(line: str) -> bool:
    stripped = line.strip()
    if len(stripped) < 8:
        return False
    non_space = [char for char in stripped if not char.isspace()]
    if not non_space:
        return False
    fill_chars = sum(1 for char in non_space if char in "_.-")
    return fill_chars / len(non_space) >= 0.7


def _confidence(role_label_count: int, indicator_count: int) -> str:
    if role_label_count >= 3 and indicator_count >= 3:
        return "high"
    if role_label_count >= 2 and indicator_count >= 2:
        return "medium"
    return "low"


def _find_structural_approval_page_candidate(
    pdf_document: PdfDocument,
) -> PdfPage | None:
    """Find an approval-page candidate via role-label pattern when heading is absent.

    Returns the single candidate page when exactly one front-matter/ambiguous page has
    sufficient role-label phrases and body lines. Returns None if 0 or >=2 candidates
    (ambiguous), or if no page passes the structural gate.
    """
    eligible = _eligible_page_numbers(pdf_document, max_scan_pages=None)
    candidates: list[PdfPage] = []
    for page in pdf_document.pages:
        if page.page_number not in eligible:
            continue
        if not page.text_blocks:
            continue
        lines = _all_usable_lines(page)
        if len(lines) < _MIN_BODY_LINES or _mostly_single_token_noise(lines):
            continue
        role_count = sum(1 for line in lines if _is_role_label_line(line))
        if role_count >= _MIN_ROLE_LABELS:
            candidates.append(page)
    return candidates[0] if len(candidates) == 1 else None


def _base_details(
    *,
    page_number: int,
    issue_type: str,
    role_label_count: int,
    advisor_label_present: bool,
    date_label_count: int,
    signature_label_count: int,
    signature_blank_count: int,
    signature_date_indicator_count: int,
    confidence: str,
    detected_via: str = "heading_gate",
) -> dict[str, str]:
    return {
        "page_number": str(page_number),
        "issue_type": issue_type,
        "role_label_count": str(role_label_count),
        "advisor_label_present": "true" if advisor_label_present else "false",
        "date_label_count": str(date_label_count),
        "signature_label_count": str(signature_label_count),
        "signature_blank_count": str(signature_blank_count),
        "signature_date_indicator_count": str(signature_date_indicator_count),
        "confidence": confidence,
        "triage_tier": "medium",
        "source_q_rule_ids": "Q013",
        "detected_via": detected_via,
    }


def _make_finding(
    *,
    page_number: int,
    issue_type: str,
    message: str,
    role_label_count: int,
    advisor_label_present: bool,
    date_label_count: int,
    signature_label_count: int,
    signature_blank_count: int,
    signature_date_indicator_count: int,
    confidence: str,
    detected_via: str = "heading_gate",
) -> AuditFinding:
    return AuditFinding(
        rule_id=_RULE_ID,
        severity=Severity.WARNING,
        page=page_number,
        message=message,
        details=_base_details(
            page_number=page_number,
            issue_type=issue_type,
            role_label_count=role_label_count,
            advisor_label_present=advisor_label_present,
            date_label_count=date_label_count,
            signature_label_count=signature_label_count,
            signature_blank_count=signature_blank_count,
            signature_date_indicator_count=signature_date_indicator_count,
            confidence=confidence,
            detected_via=detected_via,
        ),
    )


_FULL_INSTITUTION = "New Jersey Institute of Technology"
_INTERNAL_AFFILIATION_RE = re.compile(rf"(?:njit|{_FULL_INSTITUTION})[.,]?$", re.I)
_EXPANDED_AFFILIATION_RE = re.compile(
    r"(?:(?:affiliation|institution|employer)\s*:|"
    r"(?:(?:assistant|associate|distinguished|research|adjunct|clinical|visiting|full)\s+)*"
    r"professor\b[^:]*,)\s*"
    rf"{_FULL_INSTITUTION}[.,]?$", re.I,
)
_EXTERNAL_ROLE_RE = re.compile(r"\b(?:external|outside|non[- ]njit) committee member\b", re.I)
_MEMBER_FIELD_RE = re.compile(
    r"^\s*(affiliation|institution|employer|location)\s*:\s*(.*)$", re.I
)


_US_POSTAL_CODES = frozenset(
    "AL AK AZ AR CA CO CT DE FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT "
    "NE NV NH NJ NM NY NC ND OH OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY DC".split()
)


def _affiliation_city_reviews(page: PdfPage) -> list[AuditFinding]:
    """Check for an institution followed directly by a state, without a city."""
    lines = sorted(
        (line for block in page.text_blocks for line in block.lines if line.text.strip()),
        key=lambda line: (line.bbox.y0, line.bbox.x0),
    )
    # Whitespace-only runs can separate the words in both roles and institutions.
    text = [" ".join((line.text_with_separators or line.text).split()) for line in lines]
    starts = [i for i, value in enumerate(text) if _is_role_label_line(value)]
    if len(starts) < _MIN_ROLE_LABELS or _mostly_single_token_noise(text):
        return []
    findings: list[AuditFinding] = []
    for start, stop in zip(starts, starts[1:] + [len(lines)], strict=True):
        if _advisor_role_present([text[start]]) or not re.search(
            r"\bcommittee member\b", text[start], re.I
        ):
            continue
        # A wrapped location or a separate field makes the city indeterminate.
        content = [
            i for i in range(start + 1, stop)
            if text[i].casefold() != "date" and not _is_signature_label(text[i])
        ]
        if len(content) != 1:
            continue
        index = content[0]
        parts = [part.strip() for part in text[index].split(",")]
        if len(parts) != 3:
            continue
        position, institution, state = parts
        if (
            state not in _US_POSTAL_CODES
            or not re.search(r"\bprofessor\b", position, re.I)
            or not re.fullmatch(r"(?:[A-Z][\w’'-]* )+(?:Institute|University|College)", institution)
            or re.search(r"\b(?:NJIT|New Jersey Institute of Technology)\b", text[index], re.I)
        ):
            continue
        line = lines[index]
        spans = [span for span in line.spans if span.text.strip()]
        target = spans[-1].bbox if spans and spans[-1].text.strip() == state else line.bbox
        findings.append(AuditFinding(
            rule_id=_RULE_ID, severity=Severity.WARNING, page=page.page_number,
            message="Check the city for this committee affiliation.",
            details={
                "issue_type": "approval_page_affiliation_city_review",
                "triage_tier": "review",
                "bbox": format_bbox_detail(target),
                "suggested_fix": (
                    "Check the approved roster. For an outside institution, put its "
                    "city and state on the next line."
                ),
            },
        ))
    return findings


def _member_fields(
    lines: list[PdfTextLine], role: PdfTextLine
) -> list[tuple[PdfTextLine, str, str]]:
    """Read labeled fields, including adjacent PDF text runs and wrapped values."""
    fields = []
    for index, line in enumerate(lines):
        match = _MEMBER_FIELD_RE.match(line.text)
        if not match or line.bbox.y0 - role.bbox.y0 > 50:
            continue
        value = match[2].strip(" .…_—–-")
        if not value and line.baseline_y is not None:
            adjacent = sorted(
                (other for other in lines if other.bbox.x0 >= line.bbox.x1
                 and other.baseline_y is not None
                 and abs(other.baseline_y - line.baseline_y) <= 2),
                key=lambda other: other.bbox.x0,
            )
            if adjacent:
                candidate = adjacent[0].text.strip(" .…_—–-")
                if not re.match(r"^[^:]{1,40}:", candidate) and not _is_signature_label(candidate):
                    value = candidate
        if not value and index + 1 < len(lines):
            following = lines[index + 1]
            next_text = following.text.strip()
            if (
                following.bbox.y0 > line.bbox.y0 + 2
                and following.bbox.y0 - line.bbox.y1 <= max(5, line.bbox.height)
                and following.bbox.x0 >= line.bbox.x0 - 3
                and any(ch.isalnum() for ch in next_text)
                and not re.match(r"^[^:]{1,40}:", next_text)
                and not _is_signature_label(next_text)
            ):
                value = next_text
        fields.append((line, match[1].casefold(), value))
    return fields


_MemberRow = tuple[str, PdfTextLine]


def _printed_member_rows(page: PdfPage) -> list[_MemberRow | None]:
    """Keep a gap for each ambiguous block so comparisons never bridge it."""
    lines = sorted(
        (line for block in page.text_blocks for line in block.lines if line.text.strip()),
        key=lambda line: (line.bbox.y0, line.bbox.x0),
    )
    # Role labels and ranks can be split by PDF whitespace-only runs.
    text = [" ".join((line.text_with_separators or line.text).split()) for line in lines]
    starts = [i for i, value in enumerate(text) if _is_role_label_line(value)]
    if len(starts) < _MIN_ROLE_LABELS or _mostly_single_token_noise(text):
        return []
    rows: list[_MemberRow | None] = []
    for start, stop in zip(starts, starts[1:] + [len(lines)], strict=True):
        role = text[start]
        content = [
            i for i in range(start + 1, stop)
            if text[i].casefold() != "date" and not _is_signature_label(text[i])
        ]
        if (
            len(content) != 1 or _advisor_role_present([role]) or _EXTERNAL_ROLE_RE.search(role)
            or not re.search(r"\bcommittee member\b", role, re.I)
        ):
            rows.append(None)
            continue
        index = content[0]
        rows.append((text[index], lines[index]))
    return rows


def _printed_rank_review(page: PdfPage, rows: list[_MemberRow | None]) -> list[AuditFinding]:
    """Compare adjacent non-advisor members only on explicit NJIT faculty ranks."""
    ranks = {"assistant": 1, "associate": 2, "full": 3}
    previous: tuple[int, PdfTextLine] | None = None
    for row in rows:
        if row is None:
            previous = None
            continue
        text, line = row
        match = re.fullmatch(
            r"(?:(assistant|associate|full) )?professor,(?: department of [^,]+,)? (.+)",
            text, re.I,
        )
        if not match or not _INTERNAL_AFFILIATION_RE.fullmatch(match[2]):
            previous = None
            continue
        rank = ranks[(match[1] or "full").casefold()]
        if previous is not None and rank > previous[0]:
            boxes = [format_bbox_detail(item.bbox) for item in (previous[1], line)]
            return [AuditFinding(
                rule_id=_RULE_ID, severity=Severity.WARNING, page=page.page_number,
                message="Review the order of the printed NJIT faculty ranks.",
                details={
                    "issue_type": "approval_page_rank_order_review",
                    "triage_tier": "review",
                    "bbox": boxes[1],
                    "highlight_bboxes": " | ".join(boxes),
                    "suggested_fix": (
                        "Check the approved roster. Keep advisors first and list the other "
                        "NJIT faculty members in descending order of rank."
                    ),
                },
            )]
        previous = rank, line
    return []


_ACADEMIC_POSITION = (
    r"(?:(?:assistant|associate|distinguished|full) )?professor(?: of [\w &'’-]+)?"
    r"(?:, department of [\w &'’-]+)?"
)
_OTHER_INSTITUTION = re.compile(
    rf"(?i:{_ACADEMIC_POSITION}), (?:[A-Z][\w’'-]* )+(?:University|College)"
    r"(?:, (?:[A-Z][\w’'-]* )*[A-Z][\w’'-]*, [A-Z]{2})?\.?"
)
_INTERNAL_POSITION = re.compile(
    rf"(?:{_ACADEMIC_POSITION}|(?:executive |associate |assistant )?director, [\w &'’-]+)",
    re.I,
)


def _printed_affiliation_review(page: PdfPage, rows: list[_MemberRow | None]) -> list[AuditFinding]:
    """Compare printed institutions without assigning membership or rank."""
    for earlier, later in pairwise(rows):
        if earlier is None or later is None:
            continue
        position, _, institution = later[0].rpartition(", ")
        if (
            not _OTHER_INSTITUTION.fullmatch(earlier[0])
            or re.search(r"\b(?:NJIT|New Jersey Institute of Technology)\b", earlier[0], re.I)
            or not _INTERNAL_AFFILIATION_RE.fullmatch(institution)
            or not _INTERNAL_POSITION.fullmatch(position)
            or re.search(r"\b(?:University|College)\b", position, re.I)
        ):
            continue
        boxes = [format_bbox_detail(row[1].bbox) for row in (earlier, later)]
        return [AuditFinding(
            rule_id=_RULE_ID, severity=Severity.WARNING, page=page.page_number,
            message="Check the order of the printed committee affiliations.",
            details={
                "issue_type": "approval_page_affiliation_order_review",
                "triage_tier": "review",
                "bbox": boxes[1],
                "highlight_bboxes": " | ".join(boxes),
                "suggested_fix": (
                    "Check the approved roster. Keep advisors first, then list NJIT "
                    "affiliations before other institutions."
                ),
            },
        )]
    return []


def _unqualified_university_line(block: list[PdfTextLine]) -> PdfTextLine | None:
    """A single faculty affiliation ends with the university, leaving no location."""
    content = [
        line for line in block
        if not _is_signature_label(line.text) and line.text.strip().casefold() != "date"
        and not re.fullmatch(r"(?:[ivxlcdm]+|[0-9]+)", line.text.strip(), re.I)
    ]
    if len(content) != 1:
        return None
    line = content[0]
    role, comma, institution = line.text.rpartition(",")
    if (
        comma and re.search(r"\bprofessor\b", role, re.I)
        and re.fullmatch(r"(?:[A-Z][\w’'-]* )+University", institution.strip())
        and not re.search(r"\b(?:NJIT|New Jersey Institute of Technology)\b", line.text, re.I)
    ):
        return line
    return None


def _abbreviation_review(
    document: PdfDocument, page: PdfPage, affiliations: list[PdfTextLine]
) -> AuditFinding:
    """Target only the institution in matched affiliation rows, excluding the masthead."""
    source = document.pdf_source
    boxes = [format_bbox_detail(line.bbox) for line in affiliations]
    if isinstance(source, bytes) or Path(source).is_file():
        with open_pdf_source(source) as pdf:
            index = page.original_page_index
            physical = pdf[index if index is not None else page.page_number - 1]
            names = physical.search_for(_FULL_INSTITUTION)
            for i, line in enumerate(affiliations):
                row = line.bbox
                hits = [
                    rect for rect in names
                    if row.y0 <= (rect.y0 + rect.y1) / 2 <= row.y1
                    and row.x0 <= (rect.x0 + rect.x1) / 2 <= row.x1
                ]
                if len(hits) == 1:
                    boxes[i] = format_bbox_detail(tuple(hits[0]))
    return AuditFinding(
        rule_id=_RULE_ID,
        severity=Severity.WARNING,
        page=page.page_number,
        message="Review the NJIT abbreviation in the committee affiliations.",
        details={
            "issue_type": "approval_page_njit_abbreviation_review",
            "triage_tier": "review",
            "bbox": boxes[0],
            "highlight_bboxes": " | ".join(boxes),
            "suggested_fix": (
                "If the approved wording calls for abbreviations, use NJIT consistently "
                "in the committee affiliations."
            ),
        },
    )


def _explicit_committee_format_findings(
    document: PdfDocument, page: PdfPage
) -> list[AuditFinding]:
    """Recognize printed committee roles and affiliation labels, without inferring status."""
    lines = sorted(
        (line for block in page.text_blocks for line in block.lines if line.text.strip()),
        key=lambda line: (line.bbox.y0, line.bbox.x0),
    )
    starts = [index for index, line in enumerate(lines) if _is_role_label_line(line.text)]
    if len(starts) < 2:
        return []
    internal_after_external: PdfTextLine | None = None
    advisor_after_member: PdfTextLine | None = None
    empty_external_field: PdfTextLine | None = None
    missing_locations: list[PdfTextLine] = []
    expanded_affiliations: list[PdfTextLine] = []
    seen_external = False
    seen_member = False
    for start, stop in zip(starts, starts[1:] + [len(lines)], strict=True):
        role = lines[start]
        block = lines[start + 1:stop]
        fields = _member_fields(block, role)
        if missing_location := _unqualified_university_line(block):
            missing_locations.append(missing_location)
        if _advisor_role_present([role.text]):
            if seen_member and advisor_after_member is None:
                advisor_after_member = role
        else:
            seen_member = True
        external = bool(_EXTERNAL_ROLE_RE.search(role.text))
        if not external:
            expanded_affiliations.extend(
                line for line in block if _EXPANDED_AFFILIATION_RE.fullmatch(line.text.strip())
            )
        internal = any(
            kind != "location" and _INTERNAL_AFFILIATION_RE.fullmatch(value)
            for _, kind, value in fields
        )
        if external and not internal:
            seen_external = True
            if empty_external_field is None:
                empty_external_field = next(
                    (line for line, _, value in fields if not value), None
                )
        elif internal and not external and seen_external and internal_after_external is None:
            internal_after_external = role

    findings = [
        AuditFinding(
            rule_id=_RULE_ID,
            severity=Severity.WARNING,
            page=page.page_number,
            message=message,
            details={
                "issue_type": issue,
                "bbox": format_bbox_detail(line.bbox),
                "confidence": "high",
                "suggested_fix": fix,
            },
        )
        for line, issue, message, fix in (
            (advisor_after_member, "approval_page_advisor_after_committee_member",
             "An explicitly identified advisor is listed after another committee member.",
             "Place the advisor entries before the other committee entries."),
            (internal_after_external, "approval_page_njit_affiliation_after_external_member",
             "A committee entry labeled NJIT follows an explicitly labeled external member.",
             "Verify the affiliations using the approved roster and place external entries last."),
            (empty_external_field, "approval_page_external_member_affiliation_field_blank",
             "A printed affiliation or location field is blank for an explicitly external member.",
             "Use the approved affiliation and location details for the external member."),
        )
        if line is not None
    ]
    if expanded_affiliations:
        findings.append(_abbreviation_review(document, page, expanded_affiliations))
    for line in missing_locations:
        findings.append(AuditFinding(
            rule_id=_RULE_ID,
            severity=Severity.WARNING,
            page=page.page_number,
            message="Review the location of this committee affiliation.",
            details={
                "issue_type": "approval_page_university_location_review",
                "triage_tier": "review",
                "bbox": format_bbox_detail(line.bbox),
                "suggested_fix": (
                    "Check the roster. For an external university, add the city and state "
                    "or applicable region after its name."
                ),
            },
        ))
    return findings


def check_pdf_approval_page_committee_blocks(pdf_document: PdfDocument) -> list[AuditFinding]:
    """Emit P068 warnings when approval-page committee blocks look structurally sparse.

    P072: when the heading gate finds 0 matches, tries a structural role-label fallback
    on front-matter/ambiguous pages before giving up. Skips if 0 or >=2 candidates.
    """
    approval_matches = find_gate_matches_for_heading(pdf_document, _APPROVAL_HEADING)

    if len(approval_matches) == 1:
        detected_via = "heading_gate"
        page_number = approval_matches[0].page_number
        page = next(
            (p for p in pdf_document.pages if p.page_number == page_number),
            None,
        )
        if page is None or not page.text_blocks:
            return []
        page = _committee_page(page)
        body_lines = _usable_body_lines(page)
    elif len(approval_matches) == 0:
        candidate = _find_structural_approval_page_candidate(pdf_document)
        if candidate is None:
            return []
        detected_via = "structural_fallback"
        page_number = candidate.page_number
        page = _committee_page(candidate)
        body_lines = _all_usable_lines(page)
    else:
        return []

    if len(body_lines) < _MIN_BODY_LINES:
        return []

    city_reviews = _affiliation_city_reviews(page) if detected_via == "heading_gate" else []
    # Compare printed rows on restored words with their own role and noise checks.
    rows = _printed_member_rows(page)
    order_reviews = _printed_rank_review(page, rows) + _printed_affiliation_review(page, rows)
    role_label_count = sum(1 for line in body_lines if _is_role_label_line(line))
    if _mostly_single_token_noise(body_lines) or role_label_count < _MIN_ROLE_LABELS:
        return order_reviews + city_reviews

    advisor_label_present = _advisor_role_present(body_lines)
    date_label_count = sum(1 for line in body_lines if _is_date_label(line))
    signature_label_count = sum(1 for line in body_lines if _is_signature_label(line))
    signature_blank_count = sum(1 for line in body_lines if _is_signature_blank(line))
    signature_date_indicator_count = (
        date_label_count + signature_label_count + signature_blank_count
    )
    confidence = _confidence(role_label_count, signature_date_indicator_count)

    findings = _explicit_committee_format_findings(pdf_document, page)
    required_indicators = max(2, role_label_count)

    if not advisor_label_present:
        findings.append(
            _make_finding(
                page_number=page_number,
                issue_type="approval_page_advisor_role_label_missing",
                message=(
                    "APPROVAL PAGE detected but no advisor-role template label was found "
                    "among committee block lines."
                ),
                role_label_count=role_label_count,
                advisor_label_present=advisor_label_present,
                date_label_count=date_label_count,
                signature_label_count=signature_label_count,
                signature_blank_count=signature_blank_count,
                signature_date_indicator_count=signature_date_indicator_count,
                confidence=confidence,
                detected_via=detected_via,
            )
        )

    if (
        _SIGNATURE_BLOCKS_SPARSE_REPORTING_ENABLED
        and signature_date_indicator_count < required_indicators
    ):
        findings.append(
            _make_finding(
                page_number=page_number,
                issue_type="approval_page_signature_blocks_sparse",
                message=(
                    "APPROVAL PAGE committee blocks appear sparse: insufficient date/signature "
                    "structural indicators relative to detected role-label count."
                ),
                role_label_count=role_label_count,
                advisor_label_present=advisor_label_present,
                date_label_count=date_label_count,
                signature_label_count=signature_label_count,
                signature_blank_count=signature_blank_count,
                signature_date_indicator_count=signature_date_indicator_count,
                confidence=confidence,
                detected_via=detected_via,
            )
        )

    return findings + order_reviews + city_reviews
