"""Short, privacy-safe title-case line snippets and P020 display deduplication."""

from __future__ import annotations

import re
from collections.abc import Mapping, MutableSet

from njit_auditor.njit_title_case_words import (
    ARTICLES,
    CONJUNCTIONS,
    MULTIWORD_PREPOSITIONS,
    SINGLE_WORD_PREPOSITIONS,
)

_LINE_PREVIEW_MAX = 72
_BBOX_PARTS = 4
_BBOX_ROUND_DIGITS = 1

_TABLE_PREFIX_RE = re.compile(r"^table\s+\d+(?:\.\d+)*\s*", re.IGNORECASE)
_UNFINISHED_HEADING_END_RE = re.compile(
    r"(?:\b(?:a|an|and|as|at|by|for|from|in|of|on|or|the|to|with)\b|&)\s*$",
    re.IGNORECASE,
)


def _stored_minor_word_advice(details: Mapping[str, str]) -> tuple[str, str] | None:
    """Older reports may record a single correction without title_case_changes."""
    if details.get("expected_or_reason") != "minor_word_requires_lowercase":
        return None
    issue = details.get("issue_type")
    if issue == "toc_level_capitalization" and details.get("entry_level") != "2":
        return None
    if issue == "possible_title_case_issue" and details.get("caption_type") != "table":
        return None
    if issue == "possible_title_capitalization_issue" and details.get("source") not in {
        "heading", "caption",
    }:
        return None
    if issue not in {
        "possible_title_capitalization_issue", "possible_title_case_issue",
        "toc_level_capitalization", "list_of_tables_title_case",
    }:
        return None

    word = details.get("flagged_word", "")
    replacement = details.get("corrected_word", "")
    if not replacement or word != replacement.capitalize() or not replacement.islower():
        return None
    if replacement in ARTICLES or replacement == "an":
        kind = "an article"
    elif replacement in CONJUNCTIONS and replacement in SINGLE_WORD_PREPOSITIONS:
        kind = "a conjunction or preposition"
    elif replacement in CONJUNCTIONS:
        kind = "a conjunction"
    elif replacement in SINGLE_WORD_PREPOSITIONS:
        kind = "a preposition"
    else:
        # A component such as "means" can be a major word on its own.
        preview = " ".join(details.get("line_preview", "").split())
        if not any(
            word in match[0].split()
            for phrase in MULTIWORD_PREPOSITIONS
            if replacement in phrase.split()
            for match in re.finditer(r"\b" + re.escape(phrase) + r"\b", preview, re.IGNORECASE)
        ):
            return None
        kind = "part of a preposition"

    comment = f"“{word}” functions as {kind} here and should be lowercase."
    fix = f"Change “{word}” to “{replacement}”."
    if issue == "possible_title_capitalization_issue" and details.get("corrected_title_preview"):
        fix = p020_short_suggested_fix(
            word, replacement, details.get("line_preview", ""),
            source=details.get("source", ""), corrected_preview=details["corrected_title_preview"],
        )
    return comment, fix


def title_case_comment_and_fix(details: Mapping[str, str]) -> tuple[str, str] | None:
    """Use the same word-specific diagnosis in web, PDF, and text reports."""
    changes = details.get("title_case_changes", "")
    if not changes:
        return _stored_minor_word_advice(details)
    subject = details["title_case_subject"]
    context = details["title_case_context"]
    corrected = details.get("title_case_corrected", "")
    comment = f'In the {subject} “{context}”, change ' + changes.replace(" | ", ", ") + "."
    rewrite = f'Corrected {subject} “{corrected}”.' if corrected else ""
    guidance = details.get("suggested_fix", "").strip()
    if not guidance and not rewrite:
        return comment, f"Change {changes.replace(' | ', ', ')} in the {subject}."
    return comment, " ".join(part for part in (guidance, rewrite) if part)


def sanitize_title_case_line_preview(text: str, *, max_len: int = _LINE_PREVIEW_MAX) -> str:
    """Return a short, collapsed heading/table-title snippet safe for student-facing text."""
    cleaned = " ".join(text.strip().split())
    if not cleaned:
        return ""
    cleaned = _TABLE_PREFIX_RE.sub("", cleaned).strip()
    if not cleaned:
        return ""
    if len(cleaned) > max_len:
        return f"{cleaned[: max_len - 3].rstrip()}..."
    return cleaned


def title_case_subject_kind(source: str) -> str:
    """Return a short subject label for a P020 finding's `source` field."""
    return "table title" if source == "caption" else "heading"


def affected_title_phrase(preview: str, *, source: str) -> str:
    """Format a location phrase for the affected heading or table title."""
    cleaned = preview.strip()
    if not cleaned:
        return ""
    subject = title_case_subject_kind(source)
    return f'{subject} "{cleaned}"'


def _bbox_fingerprint(bbox_text: str) -> tuple[float, ...] | None:
    parts = [part.strip() for part in bbox_text.split(",")]
    if len(parts) != _BBOX_PARTS:
        return None
    try:
        return tuple(round(float(part), _BBOX_ROUND_DIGITS) for part in parts)
    except ValueError:
        return None


def p020_display_dedup_key(details: Mapping[str, str], *, page: int | None = None) -> tuple:
    """Build a presentation-layer key for exact duplicate P020 cards."""
    page_token = str(page) if page is not None else details.get("page_number", "").strip()
    preview = sanitize_title_case_line_preview(details.get("line_preview", "")).casefold()
    return (
        details.get("issue_type", "").strip(),
        page_token,
        preview,
        details.get("flagged_word", "").strip(),
        details.get("corrected_word", "").strip(),
        details.get("expected_or_reason", "").strip(),
        details.get("source", "").strip(),
        details.get("title_case_changes", ""),
    )


def _replace_whole_word(text: str, flagged_word: str, corrected_word: str) -> str | None:
    """Replace the first *whole-word* occurrence of flagged_word in text.

    Returns the updated string, or None when flagged_word is not present as a
    standalone token. Word boundaries are enforced with letter lookarounds so
    a single-letter or short token is never substituted inside a larger word
    (e.g. the "n" in "Linear" must never become "N", producing "LiNear").
    """
    if not text or not flagged_word:
        return None
    # Ligatures must count as letters so a fragment cannot replace inside
    # "Clariﬁcation" / "Baﬄe" the way ASCII-only lookarounds allowed.
    pattern = re.compile(
        rf"(?<![A-Za-zﬀﬁﬂﬃﬄ]){re.escape(flagged_word)}(?![A-Za-zﬀﬁﬂﬃﬄ])",
        re.IGNORECASE,
    )
    if pattern.search(text) is None:
        return None
    return pattern.sub(corrected_word, text, count=1)


def p020_short_suggested_fix(
    flagged_word: str,
    corrected_word: str,
    line_preview: str,
    *,
    source: str = "heading",
    corrected_preview: str = "",
) -> str:
    subject = title_case_subject_kind(source)
    preview = sanitize_title_case_line_preview(line_preview)
    # A line ending in a connector (or a truncated preview) is often only
    # the first physical line of a wrapped heading. Do not present it as a
    # complete title rewrite; name the exact word correction instead.
    if source == "heading" and (
        preview.endswith("...") or _UNFINISHED_HEADING_END_RE.search(preview)
    ):
        if flagged_word and corrected_word:
            return f'Change "{flagged_word}" to "{corrected_word}" in this heading.'
    corrected = sanitize_title_case_line_preview(corrected_preview)
    case_only_change = corrected != preview and corrected.casefold() == preview.casefold()
    if preview and corrected and case_only_change:
        # Rewrite complete titles with every flagged word corrected.
        return f'Change "{preview}" to "{corrected}".'
    if preview and flagged_word:
        updated = _replace_whole_word(preview, flagged_word, corrected_word)
        if updated is not None:
            return f'Change "{preview}" to "{updated}".'
    if flagged_word and corrected_word:
        return f'Change "{flagged_word}" to "{corrected_word}" in this {subject}.'
    return f"Correct the flagged word capitalization in this {subject}."


def p020_short_likely_problem(
    flagged_word: str,
    corrected_word: str,
    *,
    source: str = "heading",
) -> str:
    subject = title_case_subject_kind(source)
    if flagged_word and corrected_word:
        return (
            f"Likely problem: In this {subject}, '{flagged_word}' should be "
            f"capitalized as '{corrected_word}'."
        )
    return f"Likely problem: A word in this {subject} may not follow Title Case."


def p027_sentence_case_likely_problem(level: str) -> str:
    """Return the student-facing 'Likely problem' line for a P027 sentence-case issue."""
    level_label = f"Level-{level}" if level else "This"
    return (
        f"Likely problem: This {level_label} heading appears to use Title Case, "
        f"but {level_label} headings should use sentence case."
    )


def p027_sentence_case_suggested_fix(corrected_from: str, corrected_example: str) -> str:
    """Return an exact 'Change X to Y' fix when a safe replacement is available."""
    original = " ".join(corrected_from.split())
    corrected = " ".join(corrected_example.split())
    if original and corrected and original != corrected:
        return f'Change "{original}" to "{corrected}".'
    return ""


def consume_p020_display_slot(
    details: Mapping[str, str],
    seen: MutableSet[tuple],
    *,
    page: int | None = None,
) -> bool:
    """Return True when a P020 finding should remain visible; suppress exact duplicates."""
    key = p020_display_dedup_key(details, page=page)
    if key in seen:
        return False
    seen.add(key)
    return True
