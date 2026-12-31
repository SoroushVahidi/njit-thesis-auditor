"""Conservative Acknowledgements page paragraph indentation checks (P043).

Partial heuristic PDF coverage for Q044 and Q045:
  - Q044: Does the first Acknowledgements paragraph begin flush with the left margin?
  - Q045: Does every Acknowledgements paragraph after the first begin with a visible indent?

Acknowledgements page only. Does not duplicate P015 (general paragraph indentation).
Organization checks use explicitly named groups; personal details are never reported.
"""

from __future__ import annotations

import re
from collections import Counter
from itertools import pairwise

from njit_auditor.models import AuditFinding, Severity
from njit_auditor.pdf_models import PdfDocument, PdfPage, PdfTextLine, format_bbox_detail
from njit_auditor.rules.pdf_frontmatter_heading_gate import (
    find_gate_heading_page_and_y,
    find_gate_matches_for_heading,
)
from njit_auditor.rules.pdf_headings import find_named_frontmatter_headings, normalize_heading_text

INDENT_THRESHOLD_PT = 18.0
MAX_PARA_GAP_PT = 14.0
MIN_TEXT_LEN = 20
MIN_PARA_BLOCKS = 2
_HEADING_LABEL = "ACKNOWLEDGEMENTS"
_PAGE_NUM_RE = re.compile(r"^\s*[\[(]?(?:\d+|[ivxlcdm]+)[\])]?[.]?\s*$", re.IGNORECASE)


def _is_usable_line(line: PdfTextLine) -> bool:
    cleaned = " ".join(line.text.strip().split())
    if len(cleaned) < MIN_TEXT_LEN:
        return False
    if _PAGE_NUM_RE.match(cleaned):
        return False
    alpha_count = sum(ch.isalpha() for ch in cleaned)
    return alpha_count >= 10 and alpha_count / max(len(cleaned), 1) >= 0.45


def _find_ack_page_and_heading_y(
    pdf_document: PdfDocument,
) -> tuple[PdfPage, float] | None:
    """Return (page, heading_bottom_y) for the ACKNOWLEDGEMENTS page, or None."""
    for match in find_named_frontmatter_headings(pdf_document):
        if match.heading != _HEADING_LABEL:
            continue
        for page in pdf_document.pages:
            if page.page_number != match.page_number:
                continue
            for block in page.text_blocks:
                for line in block.lines:
                    if normalize_heading_text(line.text).upper() == _HEADING_LABEL:
                        return page, line.bbox.y1
    # Preserve strict matches. Only accept an unambiguous front-matter spelling
    # variant as a fallback, never a continued page as the section opening.
    matches = find_gate_matches_for_heading(pdf_document, _HEADING_LABEL)
    if len(matches) == 1 and matches[0].near_top and matches[0].match_path == "variant_map":
        match = matches[0]
        page = next(p for p in pdf_document.pages if p.page_number == match.page_number)
        return page, match.bbox.y1
    return None


def _lines_below_heading(
    page: PdfPage, heading_bottom_y: float
) -> list[PdfTextLine]:
    lines = []
    for block in page.text_blocks:
        for line in block.lines:
            if line.bbox.y0 <= heading_bottom_y + 2:
                continue
            if _is_usable_line(line):
                lines.append(line)
    return sorted(lines, key=lambda line: (line.bbox.y0, line.bbox.x0))


def _group_paragraphs(lines: list[PdfTextLine]) -> list[list[PdfTextLine]]:
    if not lines:
        return []
    groups: list[list[PdfTextLine]] = [[lines[0]]]
    left = min(line.bbox.x0 for line in lines)
    pitches = Counter(round(b.bbox.y0 - a.bbox.y0, 1) for a, b in pairwise(lines))
    most_frequent = max(pitches.values(), default=0)
    for index, line in enumerate(lines[1:], 1):
        previous = lines[index - 1]
        gap = line.bbox.y0 - previous.bbox.y1
        # A uniform baseline pitch can hide a paragraph break. Require a
        # completed line, a first-line indent and a return to the text column.
        completed = previous.text.rstrip().rstrip("\"'”’)]").endswith((".", "!", "?"))
        restart = (
            gap >= 0
            and previous.bbox.x0 - left < INDENT_THRESHOLD_PT
            and completed
            and line.bbox.x0 - left >= INDENT_THRESHOLD_PT
            and index + 1 < len(lines)
            and lines[index + 1].bbox.y0 >= line.bbox.y1
            and lines[index + 1].bbox.x0 - left < INDENT_THRESHOLD_PT
        )
        # Double spacing can also exceed the gap limit on *every* row.
        # A repeated baseline step into a flush wrap of an unfinished
        # sentence is evidence of continuity, even before a proper noun.
        pitch = round(line.bbox.y0 - previous.bbox.y0, 1)
        wrap = (
            not completed
            and line.bbox.x0 - left < INDENT_THRESHOLD_PT
            and pitches[pitch] > 1
            and pitches[pitch] == most_frequent
        )
        if (gap <= MAX_PARA_GAP_PT and not restart) or wrap:
            groups[-1].append(line)
        else:
            groups.append([line])
    return groups


# Classify only explicitly named roles. The order values follow the OGS
# front-matter example; funding and technical support are conditional.
_ACKNOWLEDGEMENT_ROLES = (
    ("advisor", r"\b(?:(?:my|our|thesis|dissertation|research)\s+advis[eo]rs?|advis[eo]rs?\s*:)"),
    ("committee", r"\b(?:(?:my|our|thesis|dissertation)\s+committee|committee members"
     r"|committee\s*:)"),
    ("financial support", r"\b(?:financial support|funding|funded by)\b"),
    ("technical support", r"\btechnical (?:support|assistance)\b"),
    ("family and friends", r"\b(?:(?:my|our)\s+(?:family|friends|parents)|family and friends)\b"),
)


def _opening_thanks(text: str) -> str:
    """Only the opening expression of thanks identifies the paragraph's recipients."""
    opening = re.split(
        r"(?<=[.!?])\s+(?=[A-Z])|\b(?:because|although|even though|or else|whereas)\b",
        text, maxsplit=1,
    )[0]
    if not re.search(
        r"\b(?:thank(?:s|ed)?|grateful|gratitude|appreciat(?:e|ion|ive)|"
        r"acknowledg(?:e|ing)|indebted|funded by)\b|^\s*(?:advis[eo]r|committee)\s*:",
        opening, re.IGNORECASE,
    ):
        return ""
    # The explanation of a contribution may mention a different person or job.
    return re.sub(r",\s*(?:who|whom|whose)\b[^,]*,\s*", " ", opening, flags=re.I)


def _opening_roles(opening: str) -> list[int]:
    clauses = re.split(r"\band\s+(?=(?:my|our|the)\b)", opening, flags=re.I)
    recipient = " and ".join(
        re.split(r"\b(?:who|whose|whom|for)\b", clause, maxsplit=1, flags=re.I)[0]
        for clause in clauses
    )
    roles = [
        index for index, (_, pattern) in enumerate(_ACKNOWLEDGEMENT_ROLES)
        if re.search(pattern, recipient if index in {0, 1, 4} else opening, re.IGNORECASE)
    ]
    recipients = [index for index in roles if index in {0, 1, 4}]
    return recipients or roles


def _includes_personal_recipients(opening: str) -> bool:
    """Check direct coordination with an academic role before any contribution clause."""
    recipients = re.split(r"\b(?:who|whose|whom|for)\b", opening, maxsplit=1, flags=re.I)[0]
    for _, role in _ACKNOWLEDGEMENT_ROLES[:2]:
        match = re.search(role, recipients, re.I)
        if match and re.fullmatch(
            r"(?:\s+members)?(?:,\s+[\w-]+)*,?\s+and\s+(?:(?:my|our)\s+)?"
            r"(?:friends(?: and family)?|parents|family(?: and friends)?)[,.!?]?\s*",
            recipients[match.end():], re.I,
        ):
            return True
    return False


def check_pdf_acknowledgements_organization(document: PdfDocument) -> list[AuditFinding]:
    """Check clearly identified groups without classifying people from their names."""
    result = find_gate_heading_page_and_y(document, _HEADING_LABEL)
    if result is None:
        return []
    page, heading_y = result
    lines = _lines_below_heading(page, heading_y)
    if not lines:
        return []
    left = min(line.bbox.x0 for line in lines)
    # OGS uses a flush first paragraph and first-line indentation thereafter.
    # Double-spaced wrapped lines can have the same gap as a paragraph break.
    paragraphs: list[list[PdfTextLine]] = []
    for line in lines:
        if (
            not paragraphs
            or line.bbox.y0 - paragraphs[-1][-1].bbox.y1 > MAX_PARA_GAP_PT
            or line.bbox.x0 - left >= INDENT_THRESHOLD_PT
        ):
            paragraphs.append([])
        paragraphs[-1].append(line)

    openings = [
        _opening_thanks(" ".join(line.text_with_separators or line.text for line in paragraph))
        for paragraph in paragraphs
    ]
    categorized = [_opening_roles(opening) for opening in openings]
    singleton = [(index, roles[0]) for index, roles in enumerate(categorized) if len(roles) == 1]
    order_violation = next(
        (index for (_, previous), (index, later) in zip(singleton, singleton[1:])
         if previous > later and {previous, later} != {2, 3}),
        None,
    )
    if order_violation is not None:
        return [AuditFinding(
            rule_id="P043",
            severity=Severity.WARNING,
            page=page.page_number,
            message="Explicitly identified Acknowledgments paragraphs appear out of order.",
            details={
                "issue_type": "acknowledgements_group_order",
                "bbox": format_bbox_detail(paragraphs[order_violation][0].bbox),
                "confidence": "high",
                "suggested_fix": (
                    "Thank the advisor, then committee, then applicable financial and technical "
                    "support, then family and friends."
                ),
            },
        )]
    # Preserve the joint advisor/committee review when both checks apply.
    joint = next((i for i, roles in enumerate(categorized[:2]) if 0 in roles and 1 in roles), None)
    target = joint
    if target is None:
        target = next(
            (i for i, opening in enumerate(openings[:2]) if _includes_personal_recipients(opening)),
            None,
        )
    if target is not None:
        return [AuditFinding(
            rule_id="P043",
            severity=Severity.WARNING,
            page=page.page_number,
            message="Human review: verify the organization of the Acknowledgments.",
            details={
                "issue_type": "acknowledgements_group_order_review",
                "bbox": format_bbox_detail(paragraphs[target][0].bbox),
                "triage_tier": "review",
                **({"personal_recipients": "true"} if joint is None else {}),
                "suggested_fix": (
                    "Check separate advisor and committee paragraphs, then applicable support, "
                    "then personal acknowledgments."
                    if joint is not None
                    else "Consider a separate paragraph for personal thanks. Place it last, "
                    "after any support groups."
                ),
            },
        )]
    return []


def check_pdf_acknowledgements_indentation(
    pdf_document: PdfDocument,
) -> list[AuditFinding]:
    """Emit P043 warnings for Acknowledgements paragraph indentation violations."""
    result = _find_ack_page_and_heading_y(pdf_document)
    if result is None:
        return []

    page, heading_bottom_y = result
    lines = _lines_below_heading(page, heading_bottom_y)
    paragraphs = _group_paragraphs(lines)

    if len(paragraphs) < MIN_PARA_BLOCKS:
        return []

    left_margin = min(line.bbox.x0 for para in paragraphs for line in para)
    findings: list[AuditFinding] = []

    first_x0 = paragraphs[0][0].bbox.x0
    delta_first = first_x0 - left_margin
    if delta_first > INDENT_THRESHOLD_PT:
        findings.append(
            AuditFinding(
                rule_id="P043",
                severity=Severity.WARNING,
                page=page.page_number,
                message=(
                    "First Acknowledgements paragraph appears to be indented rather "
                    "than flush-left, as required by NJIT guidelines."
                ),
                details={
                    "page_number": str(page.page_number),
                    "issue_type": "acknowledgements_first_paragraph_indented",
                    "paragraph_index": "0",
                    "bbox": format_bbox_detail(paragraphs[0][0].bbox),
                    "observed_x0": f"{first_x0:.1f}",
                    "expected_left_margin": f"{left_margin:.1f}",
                    "indent_delta_points": f"{delta_first:.1f}",
                    "required_indent_points": "0.0",
                    "triage_tier": "medium",
                    "source_q_rule_id": "Q044",
                },
            )
        )

    for idx, para in enumerate(paragraphs[1:], 1):
        para_x0 = para[0].bbox.x0
        delta = para_x0 - left_margin
        if delta < INDENT_THRESHOLD_PT:
            findings.append(
                AuditFinding(
                    rule_id="P043",
                    severity=Severity.WARNING,
                    page=page.page_number,
                    message=(
                        "Acknowledgements paragraph after the first appears not to be "
                        "indented, as required by NJIT guidelines."
                    ),
                    details={
                        "page_number": str(page.page_number),
                        "issue_type": "acknowledgements_subsequent_paragraph_not_indented",
                        "paragraph_index": str(idx),
                        "bbox": format_bbox_detail(para[0].bbox),
                        "observed_x0": f"{para_x0:.1f}",
                        "expected_left_margin": f"{left_margin:.1f}",
                        "indent_delta_points": f"{delta:.1f}",
                        "required_indent_points": f"{INDENT_THRESHOLD_PT:.1f}",
                        "triage_tier": "medium",
                        "source_q_rule_id": "Q045",
                    },
                )
            )

    return findings
