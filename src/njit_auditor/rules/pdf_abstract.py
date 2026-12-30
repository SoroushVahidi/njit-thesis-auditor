"""Heuristic abstract word-count check for compiled PDF files (P021).

Locates the Abstract page by the named 'ABSTRACT' heading, extracts visible
body text from that page, and checks the word count against NJIT limits.

Limitations:
- Abstract text spanning multiple pages is undercounted (only first page checked).
- Degree type (PhD/MS) cannot be reliably inferred from the PDF text layer alone;
  a conservative threshold of 400 words (PhD limit) is used.
- Word counting uses whitespace splitting and is heuristic.
"""

from __future__ import annotations

import re

from njit_auditor.models import AuditFinding, Severity
from njit_auditor.pdf_layout import open_pdf_source
from njit_auditor.pdf_models import PdfDocument, PdfPage, PdfTextLine, format_bbox_detail
from njit_auditor.rules.latex_abstract import PHD_WORD_LIMIT, count_abstract_words
from njit_auditor.rules.pdf_headings import normalize_heading_text

_ABSTRACT_HEADING = "ABSTRACT"

# Degree inference patterns from PDF title-page text
_PDF_PHD_RE = re.compile(
    r"\b(ph\.?d|doctor\w*|doctoral|dissertation)\b", re.IGNORECASE
)
_PDF_MS_RE = re.compile(
    r"\b(master\w*|m\.?s\.?|m\.?eng\.?)\b", re.IGNORECASE
)

# Named front-matter headings that signal the end of the abstract section
_NEXT_SECTION_HEADINGS = frozenset(
    [
        "APPROVAL PAGE",
        "BIOGRAPHICAL SKETCH",
        "ACKNOWLEDGEMENTS",
        "ACKNOWLEDGMENTS",
        "TABLE OF CONTENTS",
        "DEDICATION",
        "COPYRIGHT PAGE",
    ]
)

MAX_PREVIEW_LEN = 80


def _normalized_heading(line: PdfTextLine) -> str:
    return normalize_heading_text(line.text).upper()


def _page_has_abstract_heading(page: PdfPage) -> bool:
    for block in page.text_blocks:
        for line in block.lines:
            if _normalized_heading(line) == _ABSTRACT_HEADING:
                return True
    return False


def _infer_degree_from_pdf(pdf_document: PdfDocument) -> str:
    """Scan early PDF pages for PhD/MS degree indicators."""
    phd_hits = 0
    ms_hits = 0
    for page in pdf_document.pages[:5]:
        for block in page.text_blocks:
            text = block.text
            phd_hits += len(_PDF_PHD_RE.findall(text))
            ms_hits += len(_PDF_MS_RE.findall(text))
    if phd_hits > 0 and phd_hits >= ms_hits:
        return "phd"
    if ms_hits > 0 and ms_hits > phd_hits:
        return "ms"
    return "unknown"


def _abstract_body_lines(page: PdfPage) -> list[PdfTextLine]:
    """Return only lines after ABSTRACT and before the next named section."""
    lines: list[PdfTextLine] = []
    heading_seen = False
    for block in page.text_blocks:
        for line in block.lines:
            norm = _normalized_heading(line)
            if norm == _ABSTRACT_HEADING:
                heading_seen = True
                continue
            if not heading_seen:
                continue
            if norm in _NEXT_SECTION_HEADINGS:
                return lines
            if line.text.strip():
                lines.append(line)
    return lines


def _extract_abstract_body_text(page: PdfPage) -> str:
    """
    Extract text from the abstract page, skipping the ABSTRACT heading line itself.

    Conservative: only reads the single abstract page. Multi-page abstracts
    will be undercounted.
    """
    return " ".join(line.text.strip() for line in _abstract_body_lines(page))


# Mirrors FORBIDDEN_WORD_RE and FIRST_PERSON_RE from latex_abstract.py (Q004/Q005 TeX checks).
_PDF_FORBIDDEN_WORD_RE = re.compile(r"\b(paper|papers|article|articles)\b", re.IGNORECASE)
_PDF_FIRST_PERSON_I_RE = re.compile(r"(?<![A-Za-z'’])I(?![A-Za-z'’])")
_PDF_FIRST_PERSON_OTHER_RE = re.compile(
    r"\b(me|my|mine|we|us|our|ours)\b", re.IGNORECASE
)


def check_pdf_abstract_keywords(pdf_document: PdfDocument) -> list[AuditFinding]:
    """Check abstract pages through the next identifiable section or title page."""
    from njit_auditor.rules.pdf_abstract_indentation import _body_after_title_byline

    findings: list[AuditFinding] = []
    started = False
    for page in pdf_document.pages:
        lines = [line for block in page.text_blocks for line in block.lines if line.text.strip()]
        if not started:
            heading = next((i for i, line in enumerate(lines)
                            if _normalized_heading(line) == _ABSTRACT_HEADING), None)
            if heading is None:
                continue
            started = True
            lines = lines[heading + 1:]
            lines = _body_after_title_byline(lines) or lines
        elif any(_normalized_heading(line) == "BY" for line in lines[:12]):
            break
        stop = next((i for i, line in enumerate(lines) if (
            _normalized_heading(line) in _NEXT_SECTION_HEADINGS
            or _normalized_heading(line) in {"REFERENCES", "TITLE PAGE", "LIST OF FIGURES",
                                             "LIST OF TABLES", "APPENDIX", "BIBLIOGRAPHY"}
            or re.match(r"^CHAPTER\s+\d+\b", _normalized_heading(line))
        )), len(lines))
        findings.extend(_page_keywords(pdf_document, page, lines[:stop]))
        if stop < len(lines) or not lines:
            break
    return findings


def _page_keywords(
    document: PdfDocument, abstract_page: PdfPage, body_lines: list[PdfTextLine],
) -> list[AuditFinding]:
    findings: list[AuditFinding] = []

    def match_details(line: PdfTextLine, match: re.Match[str]) -> dict[str, str]:
        try:
            with open_pdf_source(document.pdf_source) as pdf:
                index = abstract_page.original_page_index
                physical = pdf[index if index is not None else abstract_page.page_number - 1]
                box = line.bbox
                words = physical.get_text("words", clip=(box.x0-1, box.y0-1, box.x1+1, box.y1+1))
                tokens = [w for w in words if w[4].strip(".,:;!?()[]") == match[0]]
                occurrence = re.compile(r"\b" + re.escape(match[0]) + r"\b")
                if len(tokens) == len(occurrence.findall(line.text)):
                    index = len(occurrence.findall(line.text[:match.start()]))
                    return {"bbox": format_bbox_detail(tuple(tokens[index][:4])),
                            "highlight_scope": "word"}
        except (IndexError, OSError, RuntimeError, ValueError):
            pass
        if line.bbox.width > 0 and line.bbox.height > 0:
            return {"bbox": format_bbox_detail(line.bbox), "highlight_scope": "line"}
        return {"highlight_unavailable": "source_line_has_no_geometry"}

    term_lines: dict[str, tuple[PdfTextLine, re.Match[str]]] = {}
    pronoun_lines: dict[str, tuple[PdfTextLine, re.Match[str]]] = {}
    for line in body_lines:
        for match in _PDF_FORBIDDEN_WORD_RE.finditer(line.text):
            term_lines.setdefault(match.group(1).lower(), (line, match))
        for match in _PDF_FIRST_PERSON_I_RE.finditer(line.text):
            if re.search(r"\b(?:type|phase|stage|class|group|part)\s+$",
                         line.text[:match.start()], re.I):
                continue
            pronoun_lines.setdefault(match.group(0).lower(), (line, match))
        for match in _PDF_FIRST_PERSON_OTHER_RE.finditer(line.text):
            # US is the ordinary country abbreviation, not the pronoun us.
            if match.group(1) == "US":
                continue
            pronoun_lines.setdefault(match.group(1).lower(), (line, match))

    for term in sorted(term_lines):
        findings.append(
            AuditFinding(
                rule_id="P078",
                severity=Severity.WARNING,
                page=abstract_page.page_number,
                message=(
                    f"Abstract uses forbidden term '{term}' "
                    "under NJIT abstract wording guidance."
                ),
                details={
                    "issue_type": "abstract_pdf_forbidden_term",
                    "term": term,
                    "source_q_rule_ids": "Q004",
                    "triage_tier": "check",
                    "confidence": "medium",
                    **match_details(*term_lines[term]),
                },
            )
        )

    for pronoun in sorted(pronoun_lines):
        findings.append(
            AuditFinding(
                rule_id="P078",
                severity=Severity.WARNING,
                page=abstract_page.page_number,
                message=(
                    f"Abstract uses first-person pronoun '{pronoun}' "
                    "under NJIT abstract wording guidance."
                ),
                details={
                    "issue_type": "abstract_pdf_first_person_pronoun",
                    "pronoun": pronoun,
                    "source_q_rule_ids": "Q005",
                    "triage_tier": "check",
                    "confidence": "medium",
                    **match_details(*pronoun_lines[pronoun]),
                },
            )
        )

    return findings


def check_pdf_abstract_word_count(pdf_document: PdfDocument) -> list[AuditFinding]:
    """Emit a conservative P021 warning if the abstract text on the Abstract page
    appears to exceed word-count limits.

    Uses a 400-word threshold (PhD limit) by default; only downgrades to MS (200)
    when the PDF text layer clearly indicates an MS-level degree.
    Does not emit a warning when count is within the inferred limit.
    """
    abstract_page: PdfPage | None = None
    for page in pdf_document.pages:
        if _page_has_abstract_heading(page):
            abstract_page = page
            break

    if abstract_page is None:
        return []

    body_text = _extract_abstract_body_text(abstract_page)
    if not body_text:
        return []

    word_count = count_abstract_words(body_text)
    if word_count == 0:
        return []

    degree = _infer_degree_from_pdf(pdf_document)

    from njit_auditor.rules.latex_abstract import MS_WORD_LIMIT  # avoid circular at module level

    if degree == "ms":
        limit = MS_WORD_LIMIT
        degree_label = "MS"
        confidence = "medium"
    else:
        limit = PHD_WORD_LIMIT
        degree_label = "PhD" if degree == "phd" else "inferred PhD (degree type uncertain)"
        confidence = "low" if degree == "unknown" else "medium"

    if word_count <= limit:
        return []

    return [
        AuditFinding(
            rule_id="P021",
            severity=Severity.WARNING,
            page=abstract_page.page_number,
            message=(
                f"Abstract word count on Abstract page ({word_count} words) appears to exceed "
                f"the {degree_label} limit of {limit} words. "
                f"Note: multi-page abstracts may be undercounted."
            ),
            details={
                "page_number": str(abstract_page.page_number),
                "word_count": str(word_count),
                "limit": str(limit),
                "inferred_degree_type": degree,
                "confidence": confidence,
                "caveat": "single-page extraction only; multi-page abstract undercounted",
            },
        )
    ]
