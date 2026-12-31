"""Conservative front-matter exact heading phrase and missing-section checks (P038)."""

from __future__ import annotations

from njit_auditor.models import AuditFinding, Severity
from njit_auditor.pdf_models import PdfDocument, PdfPage, PdfTextLine, format_bbox_detail
from njit_auditor.rules.pdf_frontmatter_heading_gate import FRONTMATTER_HEADING_VARIANTS
from njit_auditor.rules.pdf_headings import (
    EXPECTED_HEADINGS,
    TOP_ZONE_PT,
    _is_bold_line,
    find_named_frontmatter_headings,
    normalize_heading_text,
)
from njit_auditor.rules.pdf_page_numbering_regime import _classify_pages

# Required headings: must be present in every NJIT thesis/dissertation.
# Flagged as required_heading_missing when not detected.
_REQUIRED_HEADINGS: tuple[str, ...] = (
    "APPROVAL PAGE",
    "BIOGRAPHICAL SKETCH",
    "ACKNOWLEDGEMENTS",
    "TABLE OF CONTENTS",
)

# Optional headings: presence not required; only flagged for phrase mismatch.
# DEDICATION is always optional.
# LIST OF TABLES / LIST OF FIGURES: optional if document has no tables/figures.
_OPTIONAL_HEADINGS: tuple[str, ...] = (
    "DEDICATION",
    "LIST OF TABLES",
    "LIST OF FIGURES",
)

# Presence aliases include a singular heading and concatenated PDF text.
# P038-only: do not add to FRONTMATTER_HEADING_VARIANTS — that map is shared with
# gate/TOC localization and would unlock broad TOC rules on Sample A.
_P038_CONCATENATED_HEADING_VARIANTS: dict[str, str] = {
    "ACKNOWLEDGMENT": "ACKNOWLEDGEMENTS",
    "APPROVALPAGE": "APPROVAL PAGE",
    "BIOGRAPHICALSKETCH": "BIOGRAPHICAL SKETCH",
    "TABLEOFCONTENTS": "TABLE OF CONTENTS",
}

# Both plural spellings are accepted. Keep the phrase check local to P038
# so a wording correction cannot activate unrelated section or TOC rules.
_SINGULAR_ACKNOWLEDGEMENTS = frozenset({"ACKNOWLEDGMENT", "ACKNOWLEDGEMENT"})


def _singular_acknowledgements_heading(page: PdfPage) -> PdfTextLine | None:
    """Require a standalone title above the rest of the page's visible text."""
    lines = [
        line
        for block in page.text_blocks
        for line in block.lines
        if line.text.strip()
    ]
    if not lines:
        return None
    top = min(lines, key=lambda line: line.bbox.y0)
    if (
        top.bbox.y0 <= TOP_ZONE_PT
        and normalize_heading_text(top.text) in _SINGULAR_ACKNOWLEDGEMENTS
        and _is_bold_line(top)
        and all(line is top or line.bbox.y0 >= top.bbox.y1 for line in lines)
    ):
        return top
    return None


def _p038_detected_heading_set(pdf_doc: PdfDocument) -> set[str]:
    """Headings considered present for P038 missing-section checks only."""
    detected = {m.heading for m in find_named_frontmatter_headings(pdf_doc)}
    for page in pdf_doc.pages:
        for block in page.text_blocks:
            for line in block.lines:
                normalized_upper = normalize_heading_text(line.text).upper()
                if normalized_upper in EXPECTED_HEADINGS:
                    detected.add(normalized_upper)
                canonical = _P038_CONCATENATED_HEADING_VARIANTS.get(normalized_upper)
                if canonical is not None:
                    detected.add(canonical)
                canonical = FRONTMATTER_HEADING_VARIANTS.get(normalized_upper)
                if canonical is not None:
                    detected.add(canonical)
    return detected

_SECTION_KEYS: dict[str, str] = {
    "APPROVAL PAGE": "approval_page",
    "BIOGRAPHICAL SKETCH": "biographical_sketch",
    "ACKNOWLEDGEMENTS": "acknowledgements",
    "TABLE OF CONTENTS": "table_of_contents",
    "LIST OF TABLES": "list_of_tables",
    "LIST OF FIGURES": "list_of_figures",
}


def check_pdf_frontmatter_headings(pdf_doc: PdfDocument) -> list[AuditFinding]:
    """Emit P038 warnings for missing required front-matter headings or known phrase variants.

    Conservative gates:
    - No findings if no headings at all are detected (image-only / flattened PDFs).
    - required_heading_missing only for REQUIRED_HEADINGS not found anywhere — a heading
      detected under an NJIT-accepted equivalent spelling (FRONTMATTER_HEADING_VARIANTS)
      counts as present and is never also reported missing.
    - heading_phrase_not_exact only for a standalone singular acknowledgements
      heading, with either accepted plural spelling left intact.
    Does not duplicate P014 style checks or P025 structure checks.
    """
    if not pdf_doc.pages:
        return []

    regions, has_front = _classify_pages(pdf_doc)
    if not has_front:
        return []

    # Detect named headings for missing-section checks (strict + P038-local variants).
    detected_set = _p038_detected_heading_set(pdf_doc)

    singular_headings = {
        page.page_number: line
        for page in pdf_doc.pages
        if regions.get(page.page_number) == "front_matter"
        and (line := _singular_acknowledgements_heading(page)) is not None
    }
    if singular_headings:
        detected_set.add("ACKNOWLEDGEMENTS")

    # Gate: if no headings detected at all, the PDF is likely flattened/image-only.
    # Skip all checks to avoid false positives on every required section.
    if not detected_set:
        return []

    findings: list[AuditFinding] = []

    # --- Check 1: required_heading_missing ---
    for heading in _REQUIRED_HEADINGS:
        if heading in detected_set:
            continue
        section_key = _SECTION_KEYS[heading]
        findings.append(
            AuditFinding(
                rule_id="P038",
                severity=Severity.WARNING,
                message=(
                    f"Required front-matter heading '{heading}' was not detected "
                    f"in the front-matter region."
                ),
                details={
                    "issue_type": "required_heading_missing",
                    "section_key": section_key,
                    "expected_heading": heading,
                    "triage_tier": "check",
                    "confidence": "medium",
                },
            )
        )

    # --- Check 2: heading_phrase_not_exact ---
    for page_number, heading_line in singular_headings.items():
        findings.append(
            AuditFinding(
                rule_id="P038",
                severity=Severity.WARNING,
                page=page_number,
                message=(
                    f"The acknowledgments heading on page {page_number} is singular. "
                    "Use the plural form."
                ),
                details={
                    "issue_type": "heading_phrase_not_exact",
                    "section_key": "acknowledgements",
                    "expected_heading": "ACKNOWLEDGEMENTS",
                    "observed_heading_normalized": normalize_heading_text(heading_line.text),
                    "triage_tier": "check",
                    "confidence": "medium",
                    "bbox": format_bbox_detail(heading_line.bbox),
                    "suggested_fix": (
                        "Add a final S. Both ACKNOWLEDGMENTS and ACKNOWLEDGEMENTS are accepted."
                    ),
                },
            )
        )

    return findings
