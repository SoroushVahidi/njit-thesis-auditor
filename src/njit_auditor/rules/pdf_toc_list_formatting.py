"""Heuristic TOC/List entry capitalization checks (P024).

Scope: TABLE OF CONTENTS, LIST OF TABLES, and LIST OF FIGURES pages only.
Not applied to body pages, references pages, or other front-matter pages.

Source: NJIT Thesis and Dissertation Formatting Guidelines;
        Titles Examples Level 1-5.docx; Self-Self Assessment Sheet.pdf
  - TOC Level 1 chapter/front-matter entries: ALL CAPS (Q049)
  - TOC Level 2 entries: Title Case (Q050)
  - TOC Level 3 entries: Sentence case (Q051)
  - List of Tables titles: Title Case (Q065; public card R024D)
  - List of Figures descriptions: Sentence case (Q074; public card R024E)

Ester's 2026-11-09 instruction restores sentence case for figure descriptions.
The existing list_of_figures_title_case subtype is retained as a compatibility
key for R024E. Check excess capitals and lowercase starts after a subtitle
colon independently, without applying Title Case to the rest of the entry.

Terminal punctuation is owned elsewhere: P053 (List of Tables), P054
(Table of Contents), and P040 (List of Figures).
"""

from __future__ import annotations

import re
import unicodedata
from collections import Counter, defaultdict
from statistics import median

from njit_auditor.models import AuditFinding, Severity
from njit_auditor.pdf_layout import join_content_span_texts
from njit_auditor.pdf_models import BBox, PdfDocument, PdfPage, format_bbox_detail
from njit_auditor.rules.pdf_heading_levels import (
    _BODY_WORD_RE,
    _document_proper_nouns,
    _is_bold_line,
    _keeps_capital,
    _looks_like_title_case_violation,
)
from njit_auditor.rules.pdf_title_capitalization import (
    MINOR_WORDS,
    _words_with_sep_info,
    check_njit_title_case_phrase,
    is_minor_word,
    looks_like_acronym,
    normalize_title_text,
    title_case_diagnostic_details,
    tokenize_title_words,
)
from njit_auditor.rules.pdf_toc_alignment import (
    INDENT_CLUSTER_TOLERANCE_PT,
    LOGICAL_WRAP_MIN_INDENT_PT,
    LOGICAL_WRAP_Y_GAP_PT,
    TOC_ENTRY_MAX_LEFT_FRACTION,
    TocEntryLine,
    TocPageContext,
    _assemble_same_baseline_toc_rows,
    _line_text_for_toc,
    detect_toc_like_pages,
    extract_toc_logical_entry_lines,
)
from njit_auditor.rules.pdf_toc_entry_number_ordering import ambiguous_collapsed_subsections

LINE_PREVIEW_MAX = 80
MIN_ENTRY_WORDS = 3

# TOC level-classification patterns. An appendix letter occupies the chapter
# component: B.1 is level 2; B.1.7 is level 3. Explicit depth beats indentation.
_CHAPTER_RE = re.compile(r"^(?:chapter|appendix)\b", re.IGNORECASE)
_LEVEL2_NUM_RE = re.compile(r"^(?:[0-9]+|[A-Z])\.[0-9]+(?:\s|$)")
_LEVEL3_TITLE_RE = re.compile(r"^(?:[0-9]+|[A-Z])\.[0-9]+\.[0-9]+\s+(?P<title>.+)$")
_DEEPER_NUM_RE = re.compile(r"^(?:[0-9]+|[A-Z])(?:\.[0-9]+){3,}")
_SIMPLE_CAPITAL_WORD_RE = re.compile(r"^[A-Z][a-z]{2,}$")

# List-entry prefix: "Table 1." / "Figure 2." etc.
_LIST_PREFIX_RE = re.compile(
    r"^(?:table|fig(?:ure)?\.?)\s+[0-9]+(?:[.\-][0-9]+)?\s*[.):]?\s*",
    re.IGNORECASE,
)

# Leader dots: 2+ dots with optional whitespace between them (not a single terminal period).
_LEADER_STRIP_RE = re.compile(r"\s*(?:\.\s*){2,}$")

_TERMINAL_PERIOD_RE = re.compile(r"\.\s*$")

_SCIENTIFIC_SEQUENCE_RE = re.compile(r"\b[A-Z]{4,}\b")
_GLUED_SCIENTIFIC_TOKEN_RE = re.compile(r"\b[a-z]{2,}[A-Z][A-Za-z]*")
_SCIENCE_NOMENCLATURE_RE = re.compile(
    r"(?:\b(?:peptide|protein|cytochrome|bradykinin|casein)\b|β|m/z)",
    re.IGNORECASE,
)
# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _clean_entry_text(entry: TocEntryLine) -> str:
    """Return entry text with page number token and leader dots stripped."""
    text = entry.cleaned_text
    if entry.page_number_token:
        stripped = text.rstrip()
        if stripped.endswith(entry.page_number_token):
            stripped = stripped[: -len(entry.page_number_token)].rstrip()
        text = stripped
    text = _LEADER_STRIP_RE.sub("", text).strip()
    return normalize_title_text(text)


def _strip_list_prefix(text: str) -> str:
    """Strip 'Table N.' or 'Figure N.' prefix from LoT/LoF entry text."""
    match = _LIST_PREFIX_RE.match(text)
    return text[match.end() :].strip() if match else text


def _lot_title_case_is_unreliable(entry_text: str) -> bool:
    """True for LoT entries dominated by scientific nomenclature/extraction tokens.

    Protein/peptide sequences, m/z notation, Greek prefixes, and glued PDF text
    (forGATLFK/fromCytochrome) make ordinary title-case word heuristics unsafe.
    Require at least two independent signals so an ordinary title containing one
    scientific word still remains eligible for P024.
    """
    signal_count = 0
    if _SCIENTIFIC_SEQUENCE_RE.search(entry_text):
        signal_count += 1
    if _GLUED_SCIENTIFIC_TOKEN_RE.search(entry_text):
        signal_count += 1
    signal_count += min(2, len(_SCIENCE_NOMENCLATURE_RE.findall(entry_text)))
    return signal_count >= 2


def _build_indent_clusters(entries: list[TocEntryLine]) -> list[float]:
    """Build sorted indentation clusters from entry x-positions."""
    indents = sorted({e.indent_x for e in entries})
    clusters: list[float] = []
    for indent in indents:
        for idx, center in enumerate(clusters):
            if abs(indent - center) <= INDENT_CLUSTER_TOLERANCE_PT:
                clusters[idx] = (clusters[idx] + indent) / 2.0
                break
        else:
            clusters.append(indent)
    return sorted(clusters)


def _classify_toc_level(entry: TocEntryLine, indent_clusters: list[float]) -> int | None:
    """Classify TOC entry level (1, 2, 3) or None if ambiguous."""
    text = entry.cleaned_text
    if _DEEPER_NUM_RE.match(text):
        return None
    if _LEVEL3_TITLE_RE.match(text):
        return 3
    if _LEVEL2_NUM_RE.match(text):
        return 2
    if _CHAPTER_RE.match(text):
        return 1
    # Indentation-based fallback.
    if len(indent_clusters) >= 2:
        if abs(entry.indent_x - indent_clusters[0]) <= INDENT_CLUSTER_TOLERANCE_PT:
            return 1
        if abs(entry.indent_x - indent_clusters[1]) <= INDENT_CLUSTER_TOLERANCE_PT:
            return 2
    elif indent_clusters:
        if abs(entry.indent_x - indent_clusters[0]) <= INDENT_CLUSTER_TOLERANCE_PT:
            return 1
    return None


def _prose_case_counts(
    pdf_document: PdfDocument, excluded_pages: set[int]
) -> dict[str, tuple[int, int]]:
    """Count lowercase and uppercase mid-sentence words in regular prose.

    Short titles may have just one noninitial major word. Repeated
    lowercase prose use can establish ordinary usage. Repeated capitals
    in prose keep the term ambiguous.
    """
    lowercase: Counter[str] = Counter()
    uppercase: Counter[str] = Counter()
    for page in pdf_document.pages:
        if page.page_number in excluded_pages:
            continue
        for block in page.text_blocks:
            for line in block.lines:
                if _is_bold_line(line):
                    continue
                text = " ".join(join_content_span_texts(line.spans).split())
                for match in _BODY_WORD_RE.finditer(text):
                    before = text[: match.start()].rstrip()
                    if not before or before.endswith((".", "?", "!", ":")):
                        continue
                    word = match.group(1)
                    if word[0].islower():
                        lowercase[word.lower()] += 1
                    else:
                        uppercase[word.lower()] += 1
    return {
        word: (count, uppercase[word])
        for word, count in lowercase.items()
    }


def _ordinary_in_prose(word: str, counts: dict[str, tuple[int, int]]) -> bool:
    lowercase_count, uppercase_count = counts.get(word.lower(), (0, 0))
    return lowercase_count >= 3 and uppercase_count <= 1


def _level3_title_case_words(
    title: str,
    proper_nouns: frozenset[str],
    prose_case_counts: dict[str, tuple[int, int]],
) -> list[str]:
    """Return only clear ordinary-word capitals in a title-case-like L3 title.

    P027 supplies the established two-capital sentence-case signal and document
    proper-name evidence. For an exact two-word title, repeated lowercase
    body-prose usage supplies the missing independent signal. The token filter
    abstains on notation, acronyms, dotted abbreviations, hyphenated terms,
    and extraction debris.
    """
    words = title.split()
    capitalized: list[str] = []
    for index, word in enumerate(words[1:], start=1):
        if _keeps_capital(words, index, proper_nouns):
            continue
        core = word.strip(".,;:!?\"'()[]")
        core = unicodedata.normalize("NFKC", core)
        if (
            _SIMPLE_CAPITAL_WORD_RE.fullmatch(core)
            and not is_minor_word(core)
            and not looks_like_acronym(core)
        ):
            capitalized.append(core)
    if len(capitalized) >= 2 and _looks_like_title_case_violation(title, proper_nouns):
        return capitalized
    if (
        len(words) == 2
        and len(capitalized) == 1
        and not words[0].endswith((":", ";", ".", "?", "!"))
    ):
        if _ordinary_in_prose(capitalized[0], prose_case_counts):
            return capitalized
    return []


def _coordinated_toc_capital(
    title: str,
    proper_nouns: frozenset[str],
    prose_case_counts: dict[str, tuple[int, int]],
) -> list[str]:
    """Check a pair of ordinary words joined by a lowercase conjunction.

    Only the second word needs a case change. Require independent prose
    evidence for both halves to avoid treating a paired name as a title.
    """
    words = title.split()
    if len(words) != 3 or words[1] not in {"and", "or"}:
        return []
    for index in (0, 2):
        word = words[index]
        if (
            not _SIMPLE_CAPITAL_WORD_RE.fullmatch(word)
            or _keeps_capital(words, index, proper_nouns)
            or is_minor_word(word)
            or looks_like_acronym(word)
            or not _ordinary_in_prose(word, prose_case_counts)
        ):
            return []
    return [words[2]]


def _obvious_not_all_caps(text: str) -> bool:
    """Return True if text has >=2 lowercase-starting major words (implies not ALL CAPS)."""
    words = tokenize_title_words(text)
    lowercase_major = [
        w for w in words
        if len(w) > 3
        and w.lower() not in MINOR_WORDS
        and not looks_like_acronym(w)
        and w[0].islower()
    ]
    return len(lowercase_major) >= 2


# ---------------------------------------------------------------------------
# Page-level checks
# ---------------------------------------------------------------------------


def _sentence_case_colon(
    context: TocPageContext, index: int, title: str, box: BBox,
) -> AuditFinding | None:
    """Check only the subtitle initial within an otherwise sentence-case entry."""
    if ":" not in title:
        return None
    words = _words_with_sep_info(title)
    issues = []
    for issue in check_njit_title_case_phrase(title):
        if issue["reason"] != "word_after_separator_requires_capital":
            continue
        word, _, start, end = words[int(issue["position"])]
        # Exclude symbols, ratios, technical identifiers and single-letter
        # variables. A standalone article can introduce a subtitle.
        if (
            not re.search(r"(?<!:):\s+$", title[:start])
            or not word.isalpha() or (len(word) == 1 and word != "a")
            or (end < len(title) and title[end] not in " .,;:!?")
        ):
            continue
        issues.append(issue)
    if not issues:
        return None
    # A wrapped entry can omit a separately drawn phrase near the folio
    # column. Require the complete sequence on the page so that a word on
    # the next row cannot become a false subtitle initial.
    physical = sorted(
        (line for block in context.page.text_blocks for line in block.lines
         if box.y0 <= (line.bbox.y0 + line.bbox.y1) / 2 <= box.y1
         and box.x0 <= (line.bbox.x0 + line.bbox.x1) / 2 <= box.x1),
        key=lambda line: (line.baseline_y or line.bbox.y0, line.bbox.x0),
    )
    printed = normalize_title_text(" ".join(line.text for line in physical))
    if "".join(title.split()) not in "".join(printed.split()):
        return None
    toc = context.page_type == "table_of_contents"
    subject = "Level 3 Table of Contents entry" if toc else "List of Figures description"
    diagnostic = title_case_diagnostic_details(
        title, issues, subject=subject, title_bbox=box, complete=False,
    )
    details = {
        "page_number": str(context.page.page_number),
        "page_type": context.page_type,
        "issue_type": "toc_level_capitalization" if toc else "list_of_figures_title_case",
        "entry_index": str(index),
        "bbox": format_bbox_detail(box),
        "source_q_rule_id": "Q051" if toc else "Q074",
        "expected_or_reason": "word_after_colon_requires_capital",
        "flagged_word": issues[0]["word"],
        "corrected_word": issues[0]["expected"],
        "confidence": "medium",
        "suggested_fix": (
            "Capitalize the first word after the colon. Keep the rest in sentence case."
        ),
        **diagnostic,
    }
    if toc:
        details["entry_level"] = "3"
    return AuditFinding(
        rule_id="P024", severity=Severity.WARNING, page=context.page.page_number,
        message=f"A word following a colon in this {subject} starts with a lowercase letter.",
        details=details,
    )


def _check_toc_page(
    context: TocPageContext,
    entries: list[TocEntryLine],
    proper_nouns: frozenset[str],
    prose_case_counts: dict[str, tuple[int, int]],
) -> list[AuditFinding]:
    findings: list[AuditFinding] = []
    if len(entries) < 3:
        return findings
    ambiguous = ambiguous_collapsed_subsections(entries)
    indent_clusters = _build_indent_clusters(entries)
    page_number_edges = [
        entry.page_number_right_x for entry in entries
        if entry.page_number_token and entry.page_number_right_x is not None
    ]
    page_number_edge = median(page_number_edges) if len(page_number_edges) >= 3 else None
    for entry_index, entry in enumerate(entries):
        if entry_index in ambiguous:
            continue  # P060 owns the structural review before case advice.
        entry_text = _clean_entry_text(entry)
        if not entry_text or len(entry_text) < 8:
            continue
        level = _classify_toc_level(entry, indent_clusters)
        if level is None:
            continue
        min_words = 2 if level == 3 else MIN_ENTRY_WORDS
        if len(tokenize_title_words(entry_text)) < min_words:
            continue
        if level == 1:
            if _obvious_not_all_caps(entry_text):
                findings.append(
                    AuditFinding(
                        rule_id="P024",
                        severity=Severity.WARNING,
                        page=context.page.page_number,
                        message=(
                            "TOC Level 1 entry may not be in ALL CAPS as expected by "
                            "NJIT guidelines."
                        ),
                        details={
                            "page_number": str(context.page.page_number),
                            "page_type": "table_of_contents",
                            "issue_type": "toc_level_capitalization",
                            "entry_level": "1",
                            "entry_index": str(entry_index),
                            "line_preview": entry.cleaned_text[:LINE_PREVIEW_MAX],
                            "bbox": format_bbox_detail(entry.line.bbox),
                            "expected_or_reason": "Level 1 TOC entries expected ALL CAPS",
                            "confidence": "medium",
                            "source_q_rule_id": "Q049",
                            "suggested_fix": "Use ALL CAPS for this Level 1 TOC entry.",
                        },
                    )
                )
        elif level == 2:
            # The shared title tokenizer accepts straight apostrophes. PDF
            # text often uses a curly possessive apostrophe; normalize it
            # here so the trailing "s" is not treated as a separate word.
            heading = _LEVEL2_NUM_RE.sub("", entry_text, count=1)
            issues = check_njit_title_case_phrase(heading, protected_words=proper_nouns)
            if issues:
                first = issues[0]
                diagnostic = title_case_diagnostic_details(
                    heading, issues, subject="Level 2 table of contents entry",
                    title_bbox=entry.line.bbox,
                )
                findings.append(
                    AuditFinding(
                        rule_id="P024",
                        severity=Severity.WARNING,
                        page=context.page.page_number,
                        message="TOC Level 2 entry capitalization. "
                        + diagnostic["title_case_changes"],
                        details={
                            "page_number": str(context.page.page_number),
                            "page_type": "table_of_contents",
                            "issue_type": "toc_level_capitalization",
                            "entry_level": "2",
                            "entry_index": str(entry_index),
                            "line_preview": entry.cleaned_text[:LINE_PREVIEW_MAX],
                            "bbox": format_bbox_detail(entry.line.bbox),
                            "expected_or_reason": first["reason"],
                            "flagged_word": first["word"],
                            "corrected_word": first["expected"],
                            "confidence": first["confidence"],
                            "source_q_rule_id": "Q050",
                            **diagnostic,
                            "suggested_fix": "Use Title Case for this Level 2 TOC entry.",
                        },
                    )
                )
        elif level == 3:
            match = _LEVEL3_TITLE_RE.match(entry_text)
            if (
                match is None
                or not entry.page_number_token
                or entry.page_number_right_x is None
                or page_number_edge is None
                or abs(entry.page_number_right_x - page_number_edge) > 12.0
            ):
                continue
            title = match.group("title")
            colon = _sentence_case_colon(context, entry_index, title, entry.line.bbox)
            if colon:
                findings.append(colon)
            capitalized = _level3_title_case_words(
                title, proper_nouns, prose_case_counts
            ) or _coordinated_toc_capital(title, proper_nouns, prose_case_counts)
            if not capitalized:
                continue
            findings.append(AuditFinding(
                rule_id="P024",
                severity=Severity.WARNING,
                page=context.page.page_number,
                message=(
                    "A level-3 Table of Contents entry appears to use Title Case "
                    "where NJIT requires sentence case."
                ),
                details={
                    "page_number": str(context.page.page_number),
                    "page_type": "table_of_contents",
                    "issue_type": "toc_level_capitalization",
                    "entry_level": "3",
                    "entry_index": str(entry_index),
                    "line_preview": entry.cleaned_text[:LINE_PREVIEW_MAX],
                    "bbox": format_bbox_detail(entry.line.bbox),
                    "expected_or_reason": "Level 3 TOC entries expected sentence case",
                    "capitalized_major_word_count": str(len(capitalized)),
                    "confidence": "medium",
                    "source_q_rule_id": "Q051",
                    "suggested_fix": (
                        "Use sentence case: capitalize the first word and proper "
                        "names; keep acronyms and technical notation."
                    ),
                },
            ))
    return findings


_LIST_TITLE_CASE_SPECS: dict[str, tuple[str, str, str]] = {
    # page_type: (issue_type, list label, source Q-rule slot)
    "list_of_tables": ("list_of_tables_title_case", "List of Tables", "Q065"),
    "list_of_figures": ("list_of_figures_title_case", "List of Figures", "Q074"),
}

# A list entry begins with its number ("3.2", "3.2Title" when the extractor
# glues the spans) or a "Table"/"Figure" label.
_LIST_ENTRY_NUMBER_RE = re.compile(
    r"^\s*(?:(?:table|fig(?:ure)?\.?)\s*)?(?:[A-Z][.\-])?\d+(?:[.\-]\d+)*",
    re.IGNORECASE,
)


def _opening_table_title(page: PdfPage) -> tuple[str, str] | None:
    """Read a complete opening title only when a ruled table follows the block."""
    from njit_auditor.rules.pdf_captions import CAPTION_START_RE, normalize_caption_candidate_text
    from njit_auditor.rules.pdf_table_regions import (
        TABLE_RULE_EDGE_TOLERANCE_PT,
        TABLE_RULE_TOP_GAP_PT,
        _has_columns,
        aligned_table_rules,
    )
    from njit_auditor.rules.pdf_toc_alignment import _line_text_for_toc

    if page.page_rotation or page.is_visually_landscape or len(page.horizontal_rules) < 3:
        return None
    first = min(page.text_blocks, key=lambda b: b.bbox.y0, default=None)
    if first is None or len(first.lines) < 2:
        return None
    text = " ".join(_line_text_for_toc(line) for line in first.lines)
    match = CAPTION_START_RE.fullmatch(normalize_caption_candidate_text(text))
    if not match or match["label"].lower() != "table":
        return None
    for group in aligned_table_rules(page.horizontal_rules):
        if len(group) < 3:
            continue
        top, separator, *rest = sorted(group, key=lambda rule: rule.y0)
        if not -TABLE_RULE_EDGE_TOLERANCE_PT <= top.y0 - first.bbox.y1 <= TABLE_RULE_TOP_GAP_PT:
            continue
        cells = [
            line for block in page.text_blocks for line in block.lines
            if top.y0 < line.bbox.y0 < rest[-1].y0 and top.x0 <= line.bbox.x0 < top.x1
        ]
        header = [line for line in cells if line.bbox.y0 < separator.y0]
        if _has_columns(header) and len(cells) > len(header):
            return match["number"], match["body"]
    return None


def _restore_ruled_table_entries(
    document: PdfDocument, context: TocPageContext, entries: list[TocEntryLine],
) -> None:
    """Restore a dropped right-hand fragment in this check's local list rows."""
    from njit_auditor.rules.pdf_page_numbers import (
        detect_page_number_candidates,
        is_plausible_page_number_candidate,
    )
    from njit_auditor.rules.pdf_toc_alignment import (
        TOC_ENTRY_MAX_LEFT_FRACTION,
        _assemble_same_baseline_toc_rows,
        _line_text_for_toc,
    )

    # Keep margin notes excluded unless the entire reconstructed title is
    # independently present above a table on the unique printed page.
    folios: dict[str, list[int]] = {}
    for candidate in detect_page_number_candidates(document):
        if candidate.number_style == "arabic" and is_plausible_page_number_candidate(candidate):
            folios.setdefault(candidate.text.strip(), []).append(candidate.page_number)
    pages = {page.page_number: page for page in document.pages}
    for entry in entries:
        folio = entry.page_number_token
        if not entry.is_wrapped or not folio or len(folios.get(folio, [])) != 1:
            continue
        page_number = folios[folio][0]
        if page_number <= context.page.page_number:
            continue
        caption = _opening_table_title(pages[page_number])
        if caption is None:
            continue
        number, title = caption
        prefix = _LIST_ENTRY_NUMBER_RE.match(entry.cleaned_text)
        if not prefix or prefix[0] != number:
            continue
        box = entry.line.bbox
        lines = [
            line for block in context.page.text_blocks for line in block.lines
            if box.y0 <= line.bbox.y0 and line.bbox.y1 <= box.y1
            and box.x0 <= line.bbox.x0 and line.bbox.x1 <= box.x1
        ]
        if not any(
            line.bbox.x0 >= context.page.width * TOC_ENTRY_MAX_LEFT_FRACTION
            and any(char.isalpha() for char in line.text)
            for line in lines
        ):
            continue
        rows = _assemble_same_baseline_toc_rows(lines)
        full = normalize_title_text(" ".join(_line_text_for_toc(row) for row in rows))
        if not full.startswith(number + " ") or not full.endswith(folio):
            continue
        listed = full[len(number):].removesuffix(folio).rstrip(" .")
        # Wrapping can glue words or omit the body's terminal period.
        # Preserve the list's own word boundaries, case and punctuation.
        if "".join(listed.split()) == "".join(title.removesuffix(".").split()):
            entry.cleaned_text = full


def _group_wrapped_list_entries(
    entries: list[TocEntryLine],
) -> list[tuple[int, TocEntryLine, list[TocEntryLine]]]:
    """Group list rows into semantic entries: (head index, head, continuations).

    A row is a wrapped line of the entry above it when it has no entry
    number, is indented past the page's entry-start column, sits directly
    below the previous row, and that previous row has not already closed its
    entry with a numeric page number. The shared logical-entry repair only
    rejoins wraps that end on a recognizable page number, so long
    multi-panel captions and captions whose first row picked up a bogus page
    token arrive here as separate rows. Grouping them stops one title from
    being checked, and reported, once per physical line.
    """
    numbered_x = [e.indent_x for e in entries if _LIST_ENTRY_NUMBER_RE.match(e.cleaned_text)]
    if not numbered_x:
        return [(index, entry, []) for index, entry in enumerate(entries)]
    entry_start_x = min(numbered_x)

    groups: list[tuple[int, TocEntryLine, list[TocEntryLine]]] = []
    previous: TocEntryLine | None = None
    for index, entry in enumerate(entries):
        # Logical entries carry the union bbox of their rows, so compare
        # bottoms: for one-row entries this is the usual top-to-top step.
        is_continuation = (
            previous is not None
            and bool(groups)
            and not (previous.page_number_token or "").isdigit()
            and not _LIST_ENTRY_NUMBER_RE.match(entry.cleaned_text)
            and entry.indent_x >= entry_start_x + LOGICAL_WRAP_MIN_INDENT_PT
            and 0 < entry.line.bbox.y1 - previous.line.bbox.y1 <= LOGICAL_WRAP_Y_GAP_PT
        )
        if is_continuation:
            groups[-1][2].append(entry)
        else:
            groups.append((index, entry, []))
        previous = entry
    return groups


def _explanatory_issue(issues: list[dict[str, str]]) -> dict[str, str]:
    """Pick the issue whose word best explains the finding to a student.

    Prefer an ordinary lowercase word over a panel label ("a)"), a formula
    fragment, or a mixed-case unit ("pH"). Only the quoted word changes;
    the finding itself is decided by whether any issue exists.
    """
    for issue in issues:
        word = issue["word"]
        if len(word) >= 3 and word.isalpha() and word.islower():
            return issue
    return issues[0]


def _figure_title_case_words(
    sentence: str, proper_nouns: frozenset[str], prose_case_counts: dict[str, tuple[int, int]],
) -> list[str]:
    # Long descriptions can contain named techniques and acronym expansions.
    # Only a clear Title Case sentence supports a case correction without
    # guessing whether isolated internal capitals are names or technical terms.
    words = tokenize_title_words(sentence)
    if any(word[0].islower() and not is_minor_word(word) and not looks_like_acronym(word)
           for word in words[1:]):
        return []
    return _level3_title_case_words(sentence, proper_nouns, prose_case_counts)


def _numbered_list_captions(
    document: PdfDocument, excluded_pages: set[int],
) -> dict[tuple[str, str], tuple[str, str]]:
    """Index unique body captions by kind and number, with one printed Arabic folio."""
    from njit_auditor.rules.pdf_captions import CAPTION_NUMBER_PREFIX_RE, detect_caption_lines
    from njit_auditor.rules.pdf_page_numbers import (
        detect_page_number_candidates,
        is_plausible_page_number_candidate,
    )

    folios: dict[int, list[str]] = defaultdict(list)
    for candidate in detect_page_number_candidates(document):
        if candidate.number_style == "arabic" and is_plausible_page_number_candidate(candidate):
            folios[candidate.page_number].append(candidate.text.strip())
    captions: dict[tuple[str, str], list[tuple[str, int]]] = defaultdict(list)
    for caption in detect_caption_lines(document, recover_styled_labels=True):
        if (
            caption.context == "body" and caption.page_number not in excluded_pages
            and (match := CAPTION_NUMBER_PREFIX_RE.match(caption.raw_text))
        ):
            key = (caption.caption_type, match["number"])
            captions[key].append((caption.caption_body, caption.page_number))
    return {
        key: (title, folios[page][0])
        for key, matches in captions.items() if len(matches) == 1
        for title, page in matches if len(folios[page]) == 1
    }


def _confirmed_wrapped_entry(
    context: TocPageContext, entry: TocEntryLine,
    captions: dict[tuple[str, str], tuple[str, str]],
) -> tuple[str, str] | None:
    """Return the title and numbered preview only for a complete match to the body."""
    number = _LIST_ENTRY_NUMBER_RE.match(entry.cleaned_text)
    kind = "figure" if context.page_type == "list_of_figures" else "table"
    if not number or (kind, number[0]) not in captions:
        return None
    title, folio = captions[kind, number[0]]
    bounds = entry.line.bbox
    lines = [
        line for block in context.page.text_blocks for line in block.lines
        if bounds.y0 <= line.bbox.y0 and line.bbox.y1 <= bounds.y1
        and bounds.x0 <= line.bbox.x0 and line.bbox.x1 <= bounds.x1
    ]
    # The shared parser excludes possible margin notes. A matching number
    # alone must never authorize importing those words into a correction.
    if not any(
        line.bbox.x0 >= context.page.width * TOC_ENTRY_MAX_LEFT_FRACTION
        and any(c.isalpha() for c in line.text)
        for line in lines
    ):
        return None
    rows = _assemble_same_baseline_toc_rows(lines)
    full = normalize_title_text(" ".join(_line_text_for_toc(row) for row in rows))
    prefix = f"{number[0]} {title}"
    if full.startswith(prefix) and re.fullmatch(r"[. ]*" + re.escape(folio), full[len(prefix):]):
        return title, prefix
    return None


def _check_list_case_page(
    context: TocPageContext,
    entries: list[TocEntryLine],
    proper_nouns: frozenset[str],
    prose_case_counts: dict[str, tuple[int, int]],
    captions: dict[tuple[str, str], tuple[str, str]],
) -> list[AuditFinding]:
    """Check table titles and figure descriptions with their respective case policy."""
    issue_type, list_label, q_rule_id = _LIST_TITLE_CASE_SPECS[context.page_type]
    findings: list[AuditFinding] = []
    for entry_index, entry, continuations in _group_wrapped_list_entries(entries):
        head_text = _strip_list_prefix(_clean_entry_text(entry))
        raw = " ".join(_clean_entry_text(row) for row in (entry, *continuations))
        entry_text = _strip_list_prefix(normalize_title_text(raw))
        if not entry_text or len(entry_text) < 10:
            continue
        if len(tokenize_title_words(entry_text)) < MIN_ENTRY_WORDS:
            continue
        is_figure = context.page_type == "list_of_figures"
        preview = entry.cleaned_text
        confirmed = (
            _confirmed_wrapped_entry(context, entry, captions)
            if entry.is_wrapped and not continuations else None
        )
        if confirmed:
            # Keep figure case evidence independent of the location preview.
            preview = confirmed[1]
        issues: list[dict[str, str]] = []
        if not is_figure:
            title = _LIST_ENTRY_NUMBER_RE.sub("", entry_text, count=1).lstrip(" .):-")
            if confirmed:
                title = confirmed[0]
            issues = check_njit_title_case_phrase(title, protected_words=proper_nouns)
            if _lot_title_case_is_unreliable(head_text):
                # Nomenclature can look like uncapitalized prose. A positively
                # identified, standalone minor word still provides case evidence.
                issues = [i for i in issues if i["reason"] == "minor_word_requires_lowercase"]
        if is_figure:
            # Remove a numeric-only label too: it is not the first word of the
            # description. Numeric-only LoF labels are valid (Ester 2026-11-17).
            description = _LIST_ENTRY_NUMBER_RE.sub("", entry_text).lstrip(" .):-")
            if ":" in description and _LIST_ENTRY_NUMBER_RE.match(entry.cleaned_text):
                boxes = [row.line.bbox for row in (entry, *continuations)]
                colon = _sentence_case_colon(
                    context, entry_index, description,
                    BBox(
                        x0=min(b.x0 for b in boxes), y0=min(b.y0 for b in boxes),
                        x1=max(b.x1 for b in boxes), y1=max(b.y1 for b in boxes),
                    ),
                )
                if colon:
                    findings.append(colon)
            capitalized = [
                word for sentence in re.split(
                    r"(?<=[.!?])\s+|(?:\([a-z]\)|\b[a-z]\))\s*", description
                )
                for word in _figure_title_case_words(sentence, proper_nouns, prose_case_counts)
            ]
            issues = ([{"word": capitalized[0], "reason": "figure_description_sentence_case",
                        "confidence": "medium"}] if capitalized else [])
        if issues:
            first = _explanatory_issue(issues)
            details = {
                "page_number": str(context.page.page_number),
                "page_type": context.page_type,
                "issue_type": issue_type,
                "entry_index": str(entry_index),
                "line_preview": preview[:LINE_PREVIEW_MAX],
                "bbox": format_bbox_detail(entry.line.bbox),
                "expected_or_reason": first["reason"],
                "confidence": first["confidence"],
                "source_q_rule_id": q_rule_id,
            }
            if not is_figure:
                details["flagged_word"] = first["word"]
                details["corrected_word"] = first["expected"]
                boxes = [row.line.bbox for row in (entry, *continuations)]
                details.update(title_case_diagnostic_details(
                    title, issues, subject="List of Tables title",
                    title_bbox=BBox(
                        x0=min(box.x0 for box in boxes),
                        y0=min(box.y0 for box in boxes),
                        x1=max(box.x1 for box in boxes),
                        y1=max(box.y1 for box in boxes),
                    ),
                    complete=not _lot_title_case_is_unreliable(head_text),
                ))
            details["suggested_fix"] = (
                "Use sentence case for this figure description; "
                "preserve proper names, acronyms and notation."
                if is_figure else "Use Title Case for this table title."
            )
            if continuations:
                details["wrapped_line_count"] = str(1 + len(continuations))
            instruction = (
                "words to be lowercased"
                if all(issue["reason"] == "minor_word_requires_lowercase" for issue in issues)
                else "title capitalization"
            )
            findings.append(
                AuditFinding(
                    rule_id="P024",
                    severity=Severity.WARNING,
                    page=context.page.page_number,
                    message=(
                        "List of Figures description appears to use Title Case; use sentence case."
                        if is_figure else
                        f"{list_label} {instruction}. " + details["title_case_changes"]
                    ),
                    details=details,
                )
            )
    return findings


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------


def check_pdf_toc_list_formatting(pdf_document: PdfDocument) -> list[AuditFinding]:
    """Emit P024 warnings for TOC/LoT/LoF entry capitalization issues."""
    findings: list[AuditFinding] = []
    proper_nouns: frozenset[str] | None = None
    prose_case_counts: dict[str, tuple[int, int]] | None = None
    contexts = detect_toc_like_pages(pdf_document)
    excluded_pages = {context.page.page_number for context in contexts}
    captions: dict[tuple[str, str], tuple[str, str]] | None = None
    for context in contexts:
        entries = extract_toc_logical_entry_lines(context)
        if context.page_type == "list_of_tables" and any(e.is_wrapped for e in entries):
            _restore_ruled_table_entries(pdf_document, context, entries)
        if context.page_type == "table_of_contents":
            if proper_nouns is None:
                proper_nouns = _document_proper_nouns(pdf_document)
                prose_case_counts = _prose_case_counts(pdf_document, excluded_pages)
            findings.extend(_check_toc_page(
                context, entries, proper_nouns, prose_case_counts or {}
            ))
        elif context.page_type in _LIST_TITLE_CASE_SPECS:
            if captions is None and any(entry.is_wrapped for entry in entries):
                captions = _numbered_list_captions(pdf_document, excluded_pages)
            if proper_nouns is None:
                proper_nouns = _document_proper_nouns(pdf_document)
                prose_case_counts = _prose_case_counts(pdf_document, excluded_pages)
            findings.extend(_check_list_case_page(
                context, entries, proper_nouns, prose_case_counts or {}, captions or {}
            ))
    return findings
