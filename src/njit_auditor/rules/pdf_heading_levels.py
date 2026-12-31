"""Conservative PDF heading-level style checks (P027).

Detects heading-like lines using numbered-section patterns (1.1, 1.1.1, etc.)
and infers expected capitalization/punctuation style from NJIT guidelines.

NJIT expectations (Titles Examples Level 1 to 5.docx):
  Level 1: ALL CAPS, bold, centered  — P014 covers named front-matter; P027 covers body chapters.
  Level 2: Title Case, bold          — supplementary to P020 (adds coverage for non-bold PDFs).
  Level 3: Sentence case, bold       — title-case-like or an exact, corroborated TOC correction.
  Level 4: Sentence case, period, with body text starting on the same line.
  Level 5: Sentence case, period, italic — same checks; italic detection is unreliable.

Q-rule basis: Q051 (Level 3 sentence case).

Does NOT duplicate:
  - P014: named front-matter heading style (ABSTRACT, APPROVAL PAGE, etc.).
  - P020: bold-line title-case checking.
  - P024: TOC/List entry capitalization.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from njit_auditor.digital_commons_wrapper import page_identity
from njit_auditor.models import AuditFinding, Severity
from njit_auditor.pdf_layout import join_content_span_texts, open_pdf_source
from njit_auditor.pdf_models import BBox, PdfDocument, PdfPage, PdfTextLine, format_bbox_detail
from njit_auditor.rules.pdf_headings import (
    BOLD_FONT_HINT_RE,
    EXPECTED_HEADINGS,
    TOP_ZONE_PT,
    _line_centering,
    find_body_start_page,
    normalize_heading_text,
)
from njit_auditor.rules.pdf_headings import _is_bold_line as _all_letters_bold
from njit_auditor.rules.pdf_margins import LEFT_MARGIN_PT, RIGHT_MARGIN_PT
from njit_auditor.rules.pdf_page_numbers import PAGE_NUM_RE
from njit_auditor.rules.pdf_title_capitalization import (
    check_apa_title_case_phrase,
    check_njit_title_case_phrase,
    is_minor_word,
    looks_like_acronym,
    title_case_diagnostic_details,
)

# Numbered section patterns — most specific first.
_L5_RE = re.compile(r"^((?:\d+|[A-Z])\.\d+\.\d+\.\d+\.\d+)\s+(.+)$")
_L4_RE = re.compile(r"^((?:\d+|[A-Z])\.\d+\.\d+\.\d+)\s+(.+)$")
_L3_RE = re.compile(r"^((?:\d+|[A-Z])\.\d+\.\d+)\s+(.+)$")
_L2_RE = re.compile(r"^((?:\d+|[A-Z])\.\d+)\s+(.+)$")

# Level 1 body-chapter pattern: "CHAPTER N ..." or "APPENDIX A ...".
_CHAPTER_RE = re.compile(r"^(CHAPTER|APPENDIX)\s+[\dA-Z]+\s*(.*)$")

# Year-in-parens pattern — indicates a reference/citation, not a heading.
_CITATION_RE = re.compile(r"\(\d{4}\)")

# Pages to skip entirely.
_SKIP_HEADINGS: frozenset[str] = frozenset(EXPECTED_HEADINGS) | frozenset(
    ["REFERENCES", "BIBLIOGRAPHY", "WORKS CITED", "DEDICATION", "COPYRIGHT PAGE"]
)
_TOC_LIST_HEADINGS: frozenset[str] = frozenset(
    ["TABLE OF CONTENTS", "LIST OF TABLES", "LIST OF FIGURES"]
)

_TOP_ZONE_RATIO = 0.15
_MIN_HEADING_TEXT_LEN = 5
_MAX_HEADING_LINE_LEN = 150
_MAX_PREVIEW_LEN = 80
_MIN_ALPHA_RATIO = 0.50
# ≥2 non-first capitalized major words required to call text "title-case-like".
_TITLE_CASE_MAJOR_WORD_MIN = 2


def _in_margin_zone(line: PdfTextLine, page_height: float) -> bool:
    top = page_height * _TOP_ZONE_RATIO
    bottom = page_height * (1.0 - _TOP_ZONE_RATIO)
    return line.bbox.y0 < top or line.bbox.y0 > bottom


def _page_has_any_heading(page: PdfPage, headings: frozenset[str]) -> bool:
    for block in page.text_blocks:
        for line in block.lines:
            if normalize_heading_text(line.text).upper() in headings:
                return True
    return False


# A capitalized word directly followed by a number or label ("Theorem 5.2",
# "Part (i)", "Section 3") names a specific item and keeps its capital.
_REFERENCE_LABEL_RE = re.compile(r"^\(?(?:\d+(?:\.\d+)*|[ivxlcdm]+|[IVXLCDM]+|[A-Z])\)?[,.;:]?$")
_BODY_WORD_RE = re.compile(r"(?<![\w.])([A-Za-z][a-z]+)\b")
_PROPER_NOUN_MIN_OCCURRENCES = 2


def _document_proper_nouns(pdf_doc: PdfDocument) -> frozenset[str]:
    """Words the document's body text always capitalizes mid-sentence.

    Level 3-5 headings use sentence case, which still capitalizes proper
    names (Ester: "capitalizing only the first word and proper names"). A word
    written capitalized at least twice mid-sentence in non-bold body text and
    never in lowercase is treated as a proper name (e.g. "Markov").
    """
    capitalized: dict[str, int] = {}
    lowercase: set[str] = set()
    for page in pdf_doc.pages:
        for block in page.text_blocks:
            for line in block.lines:
                if _is_bold_line(line):
                    continue
                text = " ".join(join_content_span_texts(line.spans).split())
                for match in _BODY_WORD_RE.finditer(text):
                    word = match.group(1)
                    before = text[: match.start()].rstrip()
                    if not before or before.endswith((".", "?", "!", ":")):
                        continue  # sentence or line start: case says nothing
                    key = word.lower()
                    if word[0].isupper():
                        capitalized[key] = capitalized.get(key, 0) + 1
                    else:
                        lowercase.add(key)
    return frozenset(
        word
        for word, count in capitalized.items()
        if count >= _PROPER_NOUN_MIN_OCCURRENCES and word not in lowercase
    )


def _keeps_capital(words: list[str], index: int, proper_nouns: frozenset[str]) -> bool:
    """True when words[index] is a proper name or a labelled reference."""
    core = words[index].strip(".,;:!?\"'()-[]")
    if core.lower() in proper_nouns:
        return True
    following = words[index + 1] if index + 1 < len(words) else ""
    return bool(_REFERENCE_LABEL_RE.match(following))


def _looks_like_title_case_violation(
    text: str, proper_nouns: frozenset[str] = frozenset()
) -> bool:
    """Return True if text has ≥2 non-first capitalized major words (title-case signal).

    Used to detect sentence-case violations: if a Level 3–5 heading looks like it
    was written in title case, this returns True. Conservative: requires ≥2 such words.
    """
    words = text.split()
    if len(words) < 3:
        return False
    major_caps = 0
    for index, word in enumerate(words[1:], start=1):
        if _keeps_capital(words, index, proper_nouns):
            continue
        clean = word.strip(".,;:!?\"'()-[]")
        if not clean or not clean[0].isupper():
            continue
        if is_minor_word(clean.lower()):
            continue
        if looks_like_acronym(clean):
            continue
        if len(clean) <= 1:
            continue
        major_caps += 1
    return major_caps >= _TITLE_CASE_MAJOR_WORD_MIN


def _is_all_caps_phrase(text: str) -> bool:
    """Return True when ≥80% of alphabetic chars in text are uppercase."""
    alpha = [c for c in text if c.isalpha()]
    if not alpha:
        return False
    return sum(1 for c in alpha if c.isupper()) / len(alpha) >= 0.80


def _is_bold_line(line: PdfTextLine) -> bool:
    """Return True when the line's text is (mostly) bold.

    Per Titles Examples Level 1 to 5.docx, numbered Level 2-5 headings are all
    bold, including run-in titles. A body sentence can also start with a
    decimal-looking number (e.g. a statistic like "68.4 percent...").
    Requiring bold before treating a numbered-pattern match as a real
    heading candidate is what keeps such sentences from being misclassified.
    """
    if not line.spans:
        return False
    return any(
        span.bold or bool(span.font and BOLD_FONT_HINT_RE.search(span.font))
        for span in line.spans
    )


def _sentence_case_example(
    number_prefix: str, heading_text: str, proper_nouns: frozenset[str] = frozenset()
) -> str:
    """Return a conservative sentence-case rewrite of heading_text, or "" if unsafe.

    Only lowercases simple Title-Case words (single leading capital, rest
    lowercase); acronyms, hyphenated/mixed-case tokens, and numbers are left
    untouched. Returns "" if nothing would change, so callers can skip
    offering a misleading "example" when the safe rewrite is a no-op.
    """
    words = heading_text.split()
    if not words:
        return ""
    rewritten = [words[0]]
    changed = False
    for index, word in enumerate(words[1:], start=1):
        core = word.strip(".,;:!?\"'()-[]")
        if _keeps_capital(words, index, proper_nouns):
            rewritten.append(word)
            continue
        if core and core[0].isupper() and core[1:].islower() and not looks_like_acronym(core):
            lowered = word[0].lower() + word[1:]
            rewritten.append(lowered)
            changed = True
        else:
            rewritten.append(word)
    if not changed:
        return ""
    return f"{number_prefix} {' '.join(rewritten)}"


def _union_bbox(a: BBox, b: BBox) -> BBox:
    return BBox(x0=min(a.x0, b.x0), y0=min(a.y0, b.y0), x1=max(a.x1, b.x1), y1=max(a.y1, b.y1))


# A wrapped heading's second physical line sits immediately below the
# first with no blank line (verified against a real reviewed case: 0.5pt
# gap on a 13.3pt line height, ratio ~0.04). A real corpus PDF can pack a
# heading's wrap *and* the following body paragraph into the same PyMuPDF
# text block when nothing resets block segmentation between them -- e.g.
# a bold amino-acid-sequence line directly below a heading, same block,
# but a full extra line of leading below it (ratio ~1.08 in that case).
# This ratio is what actually distinguishes "still the heading" from
# "next paragraph, coincidentally bold" -- being in the same block is
# necessary but not sufficient.
_MAX_WRAP_LINE_GAP_RATIO = 0.6


def _is_tight_wrap_gap(prev_line: PdfTextLine, next_line: PdfTextLine) -> bool:
    prev_height = max(prev_line.bbox.height, 1.0)
    gap = next_line.bbox.y0 - prev_line.bbox.y1
    return gap <= _MAX_WRAP_LINE_GAP_RATIO * prev_height


def _is_continuation_line(line: PdfTextLine) -> bool:
    """A physical line that continues a wrapped heading onto a new line:
    bold (same requirement as a heading's own first line) and not itself
    the start of a new numbered or chapter/appendix heading. Does not by
    itself check vertical proximity -- see ``_is_tight_wrap_gap``, checked
    separately by the caller against the actual previous line consumed."""
    if not _is_bold_line(line):
        return False
    clean = " ".join(line.text.strip().split())
    if not clean:
        return False
    if any(pattern.match(clean) for pattern in (_L5_RE, _L4_RE, _L3_RE, _L2_RE)):
        return False
    if _CHAPTER_RE.match(clean):
        return False
    if normalize_heading_text(clean).upper() in _SKIP_HEADINGS | _TOC_LIST_HEADINGS:
        return False
    return True


def _gather_wrapped_heading(
    block_lines: list[PdfTextLine], start_index: int, heading_text: str
) -> tuple[str, PdfTextLine]:
    """Numbered NJIT headings (Level 2-5) are a single bold run that can
    wrap across more than one physical PDF line -- e.g. a long Level 4
    heading whose terminal period lands on the second line. Checking only
    the first physical line (the prior behavior) means that period is
    never seen, which is exactly the false positive Ester reported
    (level4_sentence_case_or_punctuation_issue, "the period is there, but
    the auditor does not recognize that this title ends on the second
    line" -- see docs/evaluation/ESTER_FEEDBACK_MIGRATION.md).

    Gather any immediately-following bold, non-heading continuation lines
    that sit tightly below the previous one (``_is_tight_wrap_gap``) and
    append their text, so every downstream check sees the complete
    logical heading. Same PyMuPDF text block is necessary but not
    sufficient on its own -- a real corpus PDF was found (during this
    fix's own verification) to pack a heading's wrap *and* the following
    body paragraph into one block with no other boundary between them, so
    the gap check is what actually stops the merge at the heading's real
    end. Returns the merged text and the last physical line consumed
    (used for the finding's bbox, so a wrapped heading's highlight still
    spans what was actually flagged). For a single-line heading (the
    common case), no continuation line qualifies and this is a no-op:
    merged text and last line both equal the input.
    """
    merged = heading_text
    last_line = block_lines[start_index]
    for line in block_lines[start_index + 1 :]:
        if not _is_continuation_line(line):
            break
        if not _is_tight_wrap_gap(last_line, line):
            break
        continuation = " ".join(line.text.strip().split())
        merged = f"{merged} {continuation}"
        last_line = line
    return merged, last_line


def _is_qualified_heading(text: str) -> bool:
    """Return True when heading text looks like a real heading title (not noise/equations).

    Does NOT check first-character case — lowercase-first may be a formatting error that
    level-specific checks should flag.
    """
    if len(text) < _MIN_HEADING_TEXT_LEN or len(text) > _MAX_HEADING_LINE_LEN:
        return False
    alpha = sum(1 for c in text if c.isalpha())
    if alpha / max(len(text), 1) < _MIN_ALPHA_RATIO:
        return False
    if _CITATION_RE.search(text):
        return False
    return True


@dataclass(frozen=True)
class _ExpressionSyntax:
    """A parsed node; children precede parents in the flat syntax tree."""

    kind: str
    children: tuple[int, ...] = ()
    symbolic: bool = False
    structural_product: bool = False
    compact_coefficient: bool = False


@dataclass(frozen=True)
class _ExpressionEvidence:
    """Post-parse evidence, keeping operand roles separate from word vocabulary."""

    mathematical: bool
    operand: bool
    local_prose: bool = False
    nested_prose: bool = False


_SYMBOLIC_NAMES = frozenset(
    "alpha beta gamma delta epsilon zeta eta theta iota kappa lambda mu nu xi "
    "omicron pi rho sigma tau upsilon phi chi psi omega "
    "sin cos tan cot sec csc sinh cosh tanh log ln exp sqrt".split()
)
# Identifiers have an alphabetic start and nonempty alphanumeric index segments.
# This recognizes the notation grammar, not a list of particular indexed names.
_EXPRESSION_IDENTIFIER_RE = re.compile(r"[^\W\d_][^\W_]*(?:_[^\W_]+)*")


def _classify_expression(nodes: list[_ExpressionSyntax]) -> bool:
    """Classify only after the complete suffix has parsed successfully.

    Calls and explicit operations are mathematical operands even with named
    arguments. Bare groups/word pairs supply no such evidence. Opaque word
    pairs require an operator at their own expression level: an outside call
    or operator cannot turn an ordinary prose aside into a symbolic operand.
    No lexical ambiguity decision interrupts recursive syntax recognition.
    """
    evidence: list[_ExpressionEvidence] = []
    for node in nodes:
        if not node.children:
            evidence.append(_ExpressionEvidence(False, node.symbolic))
            continue
        children = [evidence[index] for index in node.children]
        mathematical = any(child.mathematical for child in children)
        operands = all(child.operand for child in children)
        local_prose = any(child.local_prose for child in children)
        nested_prose = any(child.nested_prose for child in children)
        if node.kind == "implicit":
            structural = node.structural_product and (
                children[1].operand or children[1].mathematical or node.compact_coefficient
            )
            mathematical |= structural
            local_prose |= not structural and not operands
        elif node.kind == "binary":
            mathematical = True
            local_prose = False
        elif node.kind in {"group", "call"}:
            nested_prose |= local_prose
            local_prose = False
            mathematical |= node.kind == "call"
        elif node.kind == "unary":
            mathematical = True
        evidence.append(_ExpressionEvidence(
            mathematical,
            (operands or mathematical) and not (local_prose or nested_prose),
            local_prose,
            nested_prose,
        ))
    result = evidence[-1]
    return result.mathematical and not (result.local_prose or result.nested_prose)


def _period_precedes_math_continuation(prefix: str, text: str) -> bool:
    """Recognize a bounded complete expression following a dotted abbreviation."""
    if re.search(r"[^\W\d]+\.[^\W\d]+\.\s*$", prefix) is None:
        return False
    text = text.strip().removesuffix(".")
    if not text or len(text) > _MAX_HEADING_LINE_LEN:
        return False
    tokens = list(re.finditer(
        r"(?:\d+(?:\.\d+)?|\.\d+)(?:[eE][+-]?\d+)?|[^\W\d]\w*|<=|>=|!=|==|\*\*|[^\s]",
        text,
    ))
    closing = {"(": ")", "[": "]", "{": "}"}
    # Reject unmatched openers before recursion. Within 150 characters, balanced
    # input has at most 74 nested groups with an operand (under 310 parser
    # frames). Classification is iterative. No new depth cutoff excludes valid
    # expressions, and neither phase rewinds tokens or evaluates mathematics.
    ends: list[str] = []
    for token in tokens:
        value = token.group()
        if value in closing:
            ends.append(closing[value])
        elif value in closing.values() and (not ends or ends.pop() != value):
            return False
    if ends:
        return False
    position = 0
    nodes: list[_ExpressionSyntax] = []

    def add(node: _ExpressionSyntax) -> int:
        nodes.append(node)
        return len(nodes) - 1

    def peek() -> str:
        return tokens[position].group() if position < len(tokens) else ""

    def identifier(token: str) -> bool:
        return _EXPRESSION_IDENTIFIER_RE.fullmatch(token) is not None

    def numeric(token: str) -> bool:
        return bool(token) and (
            token[0].isdigit()
            or (token.startswith(".") and len(token) > 1 and token[1].isdigit())
        )

    def group(*, arguments: bool = False) -> int | None:
        nonlocal position
        end = closing[peek()]
        position += 1
        child = expression()
        if child is None:
            return None
        children = [child]
        while arguments and peek() == ",":
            position += 1
            child = expression()
            if child is None:
                return None
            children.append(child)
        if peek() != end:
            return None
        position += 1
        return add(_ExpressionSyntax("call" if arguments else "group", tuple(children)))

    def primary() -> tuple[int, str] | None:
        nonlocal position
        unary = False
        while peek() in {"+", "-", "−", "±"}:
            position += 1
            unary = True
        token = peek()
        if token in closing:
            result, kind = group(), "group"
        elif identifier(token) or numeric(token):
            position += 1
            if identifier(token) and peek() == "(" and (
                tokens[position - 1].end() == tokens[position].start()
            ):
                result, kind = group(arguments=True), "call"
            else:
                # Index spelling does not change the base symbol's role. Both
                # alphabetic and numeric (including multiple) indices are valid.
                base = token.split("_", 1)[0].rstrip("0123456789")
                kind = "identifier" if identifier(token) else "number"
                result = add(_ExpressionSyntax(
                    kind,
                    symbolic=numeric(token) or len(base) == 1 or base.lower() in _SYMBOLIC_NAMES,
                ))
        else:
            return None
        if result is None:
            return None
        if unary:
            result = add(_ExpressionSyntax("unary", (result,)))
        return result, kind

    def operand() -> int | None:
        first = primary()
        if first is None:
            return None
        left, kind = first
        separated = position < len(tokens) and tokens[position - 1].end() < tokens[position].start()
        # Two juxtaposed atoms are supported, not an arbitrary run of words.
        adjacent = (
            separated and (identifier(peek()) or numeric(peek()) or peek() in closing)
        ) or (
            not separated and (
                kind == "number" and (identifier(peek()) or peek() in closing)
                or kind in {"group", "call"} and peek() in closing
            )
        )
        if not adjacent:
            return left
        second = primary()
        if second is None:
            return None
        right, second_kind = second
        return add(_ExpressionSyntax(
            "implicit", (left, right),
            structural_product=(
                not separated or (kind == "number" and second_kind in {"group", "call"})
            ),
            compact_coefficient=not separated and kind == "number" and second_kind == "identifier",
        ))

    def expression() -> int | None:
        nonlocal position
        child = operand()
        if child is None:
            return None
        children = [child]
        while peek() in {"+", "-", "*", "/", "=", "<", ">", "^", "−", "×", "÷",
                         "±", "≤", "≥", "≠", "<=", ">=", "!=", "==", "**"}:
            operator = tokens[position]
            # Preserve the existing distinction between subtraction and a word
            # join, including a separated minus before a number (log -2 + alpha).
            if operator.group() == "-" and not (
                text[operator.start() - 1].isspace()
                and (text[operator.end():operator.end() + 1].isspace()
                     or (position + 1 < len(tokens) and numeric(tokens[position + 1].group())))
            ):
                return None
            position += 1
            child = operand()
            if child is None:
                return None
            children.append(child)
        return (children[0] if len(children) == 1
                else add(_ExpressionSyntax("binary", tuple(children))))

    return expression() is not None and position == len(tokens) and _classify_expression(nodes)


def _bold_run_in_has_terminal_period(line: PdfTextLine, pattern: re.Pattern[str]) -> bool:
    """Read a run-in heading's period when raw span text omits word spaces."""
    prefix_end = 0
    for span in line.spans:
        # Whitespace has no title/body role, regardless of its font. Only
        # nonblank regular text can end the bold heading run.
        if not span.bold and span.text.strip():
            break
        prefix_end += 1
    bold_spans = line.spans[:prefix_end]
    if not bold_spans or prefix_end == len(line.spans):
        return False
    tail = line.spans[prefix_end:]
    first_tail = next((span for span in tail if span.text.strip()), None)
    if first_tail is None or first_tail.italic:
        return False
    # An italic continuation or a mathematical expression is still heading content,
    # not enough evidence of an ordinary body sentence after the bold title.
    tail_text = join_content_span_texts(tail)
    if not _is_qualified_heading(tail_text) or _period_precedes_math_continuation(
        join_content_span_texts(bold_spans), tail_text
    ):
        return False
    match = pattern.match(" ".join(join_content_span_texts(bold_spans).split()))
    if match is None:
        return False
    title = match.group(2).strip()
    return _is_qualified_heading(title) and title.endswith(".")


def _finding(
    page_number: int,
    issue_type: str,
    inferred_level: str,
    heading_pattern: str,
    message: str,
    expected_or_reason: str,
    line_preview: str,
    confidence: str,
    source_q_rule_id: str = "",
    bbox: BBox | None = None,
) -> AuditFinding:
    details: dict[str, str] = {
        "page_number": str(page_number),
        "issue_type": issue_type,
        "inferred_level": inferred_level,
        "heading_pattern": heading_pattern,
        "expected_or_reason": expected_or_reason,
        "line_preview": line_preview[:_MAX_PREVIEW_LEN],
        "confidence": confidence,
    }
    if source_q_rule_id:
        details["source_q_rule_id"] = source_q_rule_id
    if bbox is not None:
        details["bbox"] = format_bbox_detail(bbox)
    return AuditFinding(
        rule_id="P027",
        severity=Severity.WARNING,
        page=page_number,
        message=message,
        details=details,
    )


def _check_line(
    page: PdfPage,
    block_lines: list[PdfTextLine],
    index: int,
    proper_nouns: frozenset[str] = frozenset(),
    *, listed_case: bool = False,
) -> list[AuditFinding]:
    line = block_lines[index]
    if _in_margin_zone(line, page.height):
        return []
    clean = " ".join(line.text.strip().split())
    if not clean or PAGE_NUM_RE.match(clean):
        return []
    if normalize_heading_text(clean).upper() in _SKIP_HEADINGS:
        return []
    if len(clean) > _MAX_HEADING_LINE_LEN:
        return []

    preview = clean[:_MAX_PREVIEW_LEN]
    results: list[AuditFinding] = []

    # Try numbered patterns, most-specific first.
    for level, pattern in [(5, _L5_RE), (4, _L4_RE), (3, _L3_RE), (2, _L2_RE)]:
        m = pattern.match(clean)
        if not m:
            continue
        number_prefix, heading_text = m.group(1), m.group(2).strip()
        if not _is_qualified_heading(heading_text):
            break  # matched pattern but text is not heading-like; skip
        if not _is_bold_line(line):
            # A body sentence that merely starts with a decimal-looking number
            # (e.g. "68.4 percent of participants...") matches the numbered
            # pattern but is not a heading — NJIT numbered headings are bold.
            break

        # A wrapped heading's terminal period (or a title-case violation
        # spanning the wrap) can land on a later physical line — see
        # _gather_wrapped_heading's docstring. finding_bbox spans the full
        # heading when it wrapped, or is just the single line otherwise.
        heading_text, last_line = _gather_wrapped_heading(block_lines, index, heading_text)
        if level in (4, 5) and line.spans:
            # Run-in level-4/5 headings can share one physical line with the
            # following ordinary body sentence. Check the bold heading run,
            # not the body text that follows its terminal period.
            bold_prefix = ""
            prefix_end = 0
            for span in line.spans:
                if not span.bold and span.text.strip():
                    break
                bold_prefix += span.text
                prefix_end += 1
            bold_match = pattern.match(" ".join(bold_prefix.split()))
            if (
                bold_match
                and len(bold_prefix) < len(line.text)
                and not _period_precedes_math_continuation(
                    bold_prefix, join_content_span_texts(line.spans[prefix_end:])
                )
            ):
                heading_text = bold_match.group(2).strip()
                last_line = line
        finding_bbox = (
            line.bbox if last_line is line else _union_bbox(line.bbox, last_line.bbox)
        )

        if level == 2:
            issues = check_apa_title_case_phrase(heading_text)
            high_conf = [i for i in issues if i.get("confidence") == "high"]
            if high_conf:
                first = high_conf[0]
                finding = _finding(
                    page.page_number,
                    issue_type="level2_title_case_issue",
                    inferred_level="2",
                    heading_pattern=number_prefix,
                    message=(
                        f"Level 2 heading on page {page.page_number} may violate "
                        f"title-case style (NJIT: Level 2 = Title Case)."
                    ),
                    expected_or_reason=(
                        f"Title Case; {first.get('reason', '?')} "
                        f"on '{first.get('word', '?')}'"
                    ),
                    line_preview=preview,
                    confidence="medium",
                    bbox=finding_bbox,
                )
                njit_issues = check_njit_title_case_phrase(
                    heading_text, protected_words=proper_nouns
                )
                if njit_issues:
                    finding.details.update(title_case_diagnostic_details(
                        heading_text, njit_issues, subject="Level 2 heading",
                        title_bbox=finding_bbox,
                    ))
                    finding.message = "Level 2 heading capitalization. " + (
                        finding.details["title_case_changes"]
                    )
                results.append(finding)

        else:  # level 3, 4, 5
            q_rule = "Q051" if level == 3 else ""
            if _looks_like_title_case_violation(heading_text, proper_nouns) or (
                level == 3 and listed_case and last_line is line and _all_letters_bold(line)
            ):
                example = _sentence_case_example(number_prefix, heading_text, proper_nouns)
                original = f"{number_prefix} {heading_text}"
                if example:
                    # Prefer an exact, safe token-level replacement over a
                    # generic style reminder when one can be computed.
                    message = (
                        f'Change "{original}" to "{example}" '
                        f"(Level {level} heading; NJIT: Level {level} = Sentence case)."
                    )
                else:
                    message = (
                        f"Change this Level {level} heading to sentence case "
                        f"(NJIT: Level {level} = Sentence Case)."
                    )
                finding = _finding(
                    page.page_number,
                    issue_type=f"level{level}_sentence_case_issue",
                    inferred_level=str(level),
                    heading_pattern=number_prefix,
                    message=message,
                    expected_or_reason="Sentence case (only first word capitalized)",
                    line_preview=preview,
                    confidence="medium",
                    source_q_rule_id=q_rule,
                    bbox=finding_bbox,
                )
                if example:
                    finding.details["corrected_example"] = example
                    finding.details["corrected_from"] = original
                    ranges = [
                        f"{word.start()},{word.end()}"
                        for word, corrected in zip(re.finditer(r"\S+", original),
                                                   example.split(), strict=True)
                        if word[0] != corrected
                    ]
                    finding.details.update(
                        _title_case_text=original,
                        _title_case_bbox=format_bbox_detail(finding_bbox),
                        _title_case_ranges=" | ".join(ranges),
                    )
                results.append(finding)
            # Level 4/5: heading text should end with a period.
            if (
                level in (4, 5)
                and not heading_text.rstrip().endswith(".")
                and not _bold_run_in_has_terminal_period(line, pattern)
            ):
                results.append(_finding(
                    page.page_number,
                    issue_type=f"level{level}_sentence_case_or_punctuation_issue",
                    inferred_level=str(level),
                    heading_pattern=number_prefix,
                    message=(
                        f"Level {level} heading on page {page.page_number} may be "
                        f"missing a required terminal period "
                        f"(NJIT: Level {level} heading ends with a period)."
                    ),
                    expected_or_reason="Heading text should end with a period '.'",
                    line_preview=preview,
                    confidence="low",
                    source_q_rule_id=q_rule,
                    bbox=finding_bbox,
                ))
        break  # apply only the most specific matched level

    else:
        # No numbered pattern matched — check for Level 1 body-chapter headings.
        m1 = _CHAPTER_RE.match(clean)
        if m1:
            title_part = m1.group(2).strip()
            if title_part and len(title_part) >= 3 and not _is_all_caps_phrase(title_part):
                results.append(_finding(
                    page.page_number,
                    issue_type="level1_not_all_caps",
                    inferred_level="1",
                    heading_pattern="CHAPTER/APPENDIX",
                    message=(
                        f"Chapter/Appendix heading on page {page.page_number} title "
                        f"may not be ALL CAPS (NJIT: Level 1 = ALL CAPS)."
                    ),
                    expected_or_reason="ALL CAPS heading title after CHAPTER/APPENDIX N",
                    line_preview=preview,
                    confidence="medium",
                    bbox=line.bbox,
                ))

    return results


def _wrapped_chapter_alignment(page: PdfPage, lines: list[PdfTextLine]) -> list[AuditFinding]:
    """Check a title pair between a chapter label and its first numbered section."""
    if len(lines) < 4:
        return []
    label, first, last, child = lines[:4]
    chapter = re.fullmatch(r"CHAPTER\s*(\d+)", label.text.strip())
    section = _L2_RE.fullmatch(child.text.strip())
    if (
        not chapter or label.bbox.y0 > TOP_ZONE_PT
        or not section or section[1].split(".")[0] != chapter[1]
        or not _is_qualified_heading(section[2])
        or any(
            line.line_dir not in (None, (1.0, 0.0)) or not _all_letters_bold(line)
            for line in lines[:4]
        )
    ):
        return []
    # A wrap has a shorter pitch than either surrounding gap. Exclude
    # adjacent captions and overlapping rows, including split columns.
    pitch = last.bbox.y0 - first.bbox.y0
    if (
        pitch >= min(first.bbox.y0 - label.bbox.y0, child.bbox.y0 - last.bbox.y0)
        or any(a.bbox.y1 > b.bbox.y0 for a, b in zip(lines[:3], lines[1:4], strict=True))
        or any(
            not line.text.isupper() or not _is_qualified_heading(line.text)
            or re.match(r"^(?:CHAPTER|APPENDIX|TABLE|FIGURE|SCHEME)\s+\w|^\d+\.", line.text)
            for line in (first, last)
        )
    ):
        return []

    def alignment(line: PdfTextLine) -> tuple[bool, float, str]:
        return _line_centering(
            line, LEFT_MARGIN_PT, page.width - RIGHT_MARGIN_PT, page_width=page.width,
        )

    if not alignment(label)[0]:
        return []
    results = []
    for line in (first, last):
        centered, offset, confidence = alignment(line)
        if centered or confidence != "high":
            continue
        finding = _finding(
            page.page_number,
            issue_type="level1_title_not_centered",
            inferred_level="1",
            heading_pattern="CHAPTER",
            message="A wrapped chapter title line is off center.",
            expected_or_reason="Center each line of the Level 1 chapter title.",
            line_preview="",
            confidence=confidence,
            bbox=line.bbox,
        )
        finding.details["center_offset_pt"] = f"{offset:.1f}"
        results.append(finding)
    return results


def _level_four_run_in_layout(
    pdf_doc: PdfDocument, page: PdfPage, lines: list[PdfTextLine],
) -> list[AuditFinding]:
    """Check a complete parent, run-in title and following prose sequence.

    The parent and child can share the top of a page. Require the prose
    itself to be in the body and to establish the local line pitch.
    """
    from njit_auditor.rules.pdf_body_spacing import _is_body_text_line
    from njit_auditor.rules.pdf_table_regions import line_in_table, table_regions

    results: list[AuditFinding] = []
    for i, title in enumerate(lines):
        match = _L4_RE.fullmatch(title.text.strip())
        if not match or not i or i + 2 >= len(lines) or not match[2].endswith("."):
            continue
        parent, prose, following = lines[i - 1], lines[i + 1], lines[i + 2]
        section = _L3_RE.fullmatch(parent.text.strip())
        if (
            not section or section[1] != match[1].rsplit(".", 1)[0]
            or not _is_qualified_heading(match[2]) or not _is_qualified_heading(section[2])
            or not _is_bold_line(parent) or not _is_bold_line(title)
            or any(not s.bold for s in title.spans if s.text.strip())
            or not all(
                _is_body_text_line(line, page.height) and not _is_bold_line(line)
                for line in (prose, following)
            )
            or any(
                line.line_dir not in (None, (1.0, 0.0))
                or abs(line.bbox.x0 - title.bbox.x0) > _SPLIT_BASELINE_TOLERANCE_PT
                for line in (parent, prose, following, title)
            )
        ):
            continue
        if title.baseline_y is None or prose.baseline_y is None or following.baseline_y is None:
            continue
        pitch = following.baseline_y - prose.baseline_y
        if (
            parent.bbox.y1 > title.bbox.y0 or title.bbox.y1 > prose.bbox.y0
            or prose.bbox.y1 > following.bbox.y0
            or abs(prose.baseline_y - title.baseline_y - pitch) > _SPLIT_BASELINE_TOLERANCE_PT
            or line_in_table(title, table_regions(page))
        ):
            continue
        # A long heading can wrap naturally. Check the actual first word
        # against the space left on the heading line before reporting a break.
        start = prose.text.split()[0]
        if not start.isalpha() or not start[0].isupper():
            continue
        with open_pdf_source(pdf_doc.pdf_source) as source:
            physical = source[page_identity(page).original_page_index]
            box = prose.bbox
            words = physical.get_text("words", clip=(box.x0, box.y0, box.x1, box.y1))
        if len(words) < 2 or words[0][4] != start:
            continue
        if title.bbox.x1 + words[1][0] - words[0][0] > prose.bbox.x1:
            continue
        results.append(_finding(
            page.page_number, issue_type="level4_text_starts_on_next_line",
            inferred_level="4", heading_pattern=match[1],
            message="The paragraph starts below the Level 4 heading.",
            expected_or_reason="Start the paragraph on the same line after the heading period.",
            line_preview=title.text, confidence="medium", bbox=title.bbox,
        ))
    return results


def _listed_sections(
    pdf_doc: PdfDocument, proper_nouns: frozenset[str],
) -> tuple[dict[int, set[str]], dict[int, set[str]]]:
    """Index listed sections and exact short-title P024 corrections by body page."""
    from njit_auditor.rules.pdf_toc_alignment import (
        detect_toc_like_pages,
        extract_toc_entry_lines,
        extract_toc_logical_entry_lines,
    )
    from njit_auditor.rules.pdf_toc_list_formatting import (
        _check_toc_page,
        _clean_entry_text,
        _prose_case_counts,
    )

    start = find_body_start_page(pdf_doc)
    if start is None:
        return {}, {}
    titles: dict[int, set[str]] = {}
    corrections: dict[int, set[str]] = {}
    counts = None
    contexts = detect_toc_like_pages(pdf_doc)
    for context in contexts:
        if context.page_type != "table_of_contents" or context.page.page_number >= start:
            continue
        for entry in extract_toc_entry_lines(context):
            folio = entry.page_number_token
            if not folio or not re.fullmatch(r"[1-9]\d{0,3}", folio):
                continue
            text = "".join(entry.cleaned_text.split()).removesuffix(folio).rstrip(".")
            if ":" in text or _L3_RE.match(entry.cleaned_text):
                titles.setdefault(start + int(folio) - 1, set()).add(text.casefold())

        # Two major words, optionally joined by "and" or "or", supply only
        # one noninitial capital. Require P024 to confirm the prose usage
        # and page column. Preserve the exact conjunction and case.
        entries = extract_toc_logical_entry_lines(context)
        candidates: dict[int, tuple[int, str]] = {}
        for index, entry in enumerate(entries):
            folio = entry.page_number_token
            title = _clean_entry_text(entry)
            match = _L3_RE.fullmatch(title)
            if (
                match and re.fullmatch(r"[A-Za-z]+(?: and| or)? [A-Z][a-z]+", match[2])
                and folio and re.fullmatch(r"[1-9]\d{0,3}", folio)
            ):
                candidates[index] = (start + int(folio) - 1, title)
        if not candidates:
            continue
        if counts is None:
            counts = _prose_case_counts(pdf_doc, {c.page.page_number for c in contexts})
        for issue in _check_toc_page(context, entries, proper_nouns, counts):
            if issue.details.get("entry_level") != "3":
                continue
            candidate = candidates.get(int(issue.details["entry_index"]))
            if candidate:
                page_number, title = candidate
                corrections.setdefault(page_number, set()).add(title)
    return titles, corrections


def _listed_terminal_period(
    doc: PdfDocument, page: PdfPage, line: PdfTextLine, listed: set[str],
) -> AuditFinding | None:
    """Confirm the period itself on a stand-alone Level 3 heading."""
    from njit_auditor.rules.pdf_indentation import _AMBIGUOUS_PERIOD_ENDING_RE

    match = _L3_RE.fullmatch(line.text)
    if (
        not match or not re.search(r"\s[a-z]+\.$", line.text)
        or _AMBIGUOUS_PERIOD_ENDING_RE.search(line.text)
        or not _is_qualified_heading(match[2]) or _in_margin_zone(line, page.height)
        or "".join(line.text[:-1].split()).casefold() not in listed
        or not all(span.bold for span in line.spans if span.text.strip())
        or page.page_rotation or page.is_visually_landscape
    ):
        return None
    box = line.bbox
    clip = (box.x0 - 1, box.y0 - 1, box.x1 + 1, box.y1 + 1)
    try:
        with open_pdf_source(doc.pdf_source) as source:
            physical = source[page_identity(page).original_page_index]
            blocks = physical.get_text("rawdict", clip=clip, flags=0)["blocks"]
    except (OSError, RuntimeError, ValueError, IndexError):
        return None
    targets = [
        char["bbox"] for block in blocks for row in block.get("lines", [])
        for span in row["spans"] for char in span["chars"]
        if char["c"] == "." and abs(char["bbox"][2] - box.x1) <= _SPLIT_BASELINE_TOLERANCE_PT
    ]
    if len(targets) != 1:
        return None
    left, top, right, bottom = targets[0]
    return _finding(
        page.page_number, issue_type="level3_terminal_period",
        inferred_level="3", heading_pattern=match[1],
        message="The Level 3 heading ends with a period.",
        expected_or_reason="Remove the terminal period from this Level 3 heading.",
        line_preview="", confidence="high", bbox=BBox(x0=left, y0=top, x1=right, y1=bottom),
    )


def _subtitle_initial(
    page: PdfPage, line: PdfTextLine, listed: set[str], proper_nouns: frozenset[str],
) -> AuditFinding | None:
    """Only the first word of a confirmed colon subtitle starts a new case run."""
    match = _L3_RE.fullmatch(line.text)
    if (
        not match or line.text.count(":") != 1 or not _is_qualified_heading(match[2])
        or "".join(line.text.split()).casefold() not in listed
        or not all(span.bold for span in line.spans if span.text.strip())
    ):
        return None
    title, subtitle = match[2].split(":")
    words = subtitle.split()
    if not title[-1:].isalpha() or not subtitle.startswith(" ") or len(words) < 2:
        return None
    word = words[0]
    if not re.fullmatch(r"[a-z]+", word) or word in proper_nouns or is_minor_word(word):
        return None
    # Reuse only the separator diagnostic. The remaining words of a Level 3
    # heading follow sentence case, not title case.
    if not any(
        issue["reason"] == "word_after_separator_requires_capital" and issue["word"] == word
        for issue in check_njit_title_case_phrase(match[2], protected_words=proper_nouns)
    ):
        return None
    targets = [
        span for prev, span in zip(line.spans, line.spans[1:])
        if prev.text.rstrip().endswith(":") and span.text.strip() == word
    ]
    if len(targets) != 1:
        return None
    return _finding(
        page.page_number, issue_type="level3_subtitle_initial_lowercase",
        inferred_level="3", heading_pattern=match[1],
        message="The subtitle after the colon starts with a lowercase letter.",
        expected_or_reason="Capitalize the first word after the colon in this Level 3 heading.",
        line_preview="", confidence="medium", source_q_rule_id="Q051", bbox=targets[0].bbox,
    )


def check_pdf_heading_level_styles(pdf_doc: PdfDocument) -> list[AuditFinding]:
    """Emit P027 warnings for numbered headings that violate expected level-specific style.

    Classify numbered sections and chapter headings with clear layout evidence.
    Pages with named front-matter headings, TOC/List headings, or references are skipped.
    """
    findings: list[AuditFinding] = []
    proper_nouns = _document_proper_nouns(pdf_doc)
    listed, corrections = _listed_sections(pdf_doc, proper_nouns)
    for page in pdf_doc.pages:
        if _page_has_any_heading(page, _SKIP_HEADINGS):
            continue
        if _page_has_any_heading(page, _TOC_LIST_HEADINGS):
            continue
        if not (
            page.page_rotation or page.is_visually_landscape or page.text_extraction_unavailable
        ):
            ordered = sorted(
                (line for block in page.text_blocks for line in block.lines if line.text.strip()),
                key=lambda line: (line.bbox.y0, line.bbox.x0),
            )
            findings.extend(_wrapped_chapter_alignment(page, ordered))
            findings.extend(_level_four_run_in_layout(pdf_doc, page, ordered))
        merged = _split_number_headings(page)
        unique = {}
        if page.page_number in listed:
            unique = _split_number_headings(page, require_unique_title=True)
            for line in unique.values():
                period = _listed_terminal_period(pdf_doc, page, line, listed[page.page_number])
                if period is not None:
                    findings.append(period)
                issue = _subtitle_initial(page, line, listed[page.page_number], proper_nouns)
                if issue is not None:
                    findings.append(issue)
        for block in page.text_blocks:
            lines = [merged.get(id(line), line) for line in block.lines]
            for index, line in enumerate(lines):
                key = id(block.lines[index])
                listed_case = (
                    page.page_number in corrections
                    and not (page.page_rotation or page.is_visually_landscape)
                    and (key not in merged or key in unique)
                    and " ".join(line.text.split()) in corrections[page.page_number]
                )
                findings.extend(_check_line(
                    page, lines, index, proper_nouns, listed_case=listed_case,
                ))
    findings.extend(_single_run_subtitles(pdf_doc, proper_nouns))
    return findings


# A bold line holding only a section number ("3.4.3"), with the heading text
# extracted as a separate line on the same baseline to its right.
_NUMBER_ONLY_RE = re.compile(r"^(?:\d+|[A-Z])(?:\.\d+)+\.?$")
_SPLIT_BASELINE_TOLERANCE_PT = 2.0
_SPLIT_MAX_GAP_PT = 72.0


def _split_number_headings(
    page: PdfPage, *, number_pattern: re.Pattern[str] = _NUMBER_ONLY_RE,
    require_unique_title: bool = False,
) -> dict[int, PdfTextLine]:
    """Map each split heading's title line to one line carrying number + title.

    Some PDFs extract a numbered heading's number and its title as two lines
    (sometimes in different text blocks), so the numbered-heading patterns,
    which need "3.4.3 Title" on one line, never see the heading. Rejoin them
    only when both parts are bold and share a baseline, with the title just
    to the right of the number; the number-only line then matches no pattern
    on its own, so the heading is checked exactly once. Callers can require
    a unique title to abstain when multiple columns could match the number.
    """
    lines = [line for block in page.text_blocks for line in block.lines]
    numbers = [
        line
        for line in lines
        if number_pattern.match(line.text.strip()) and _is_bold_line(line)
    ]
    merged: dict[int, PdfTextLine] = {}
    for number in numbers:
        candidates = [
            line
            for line in lines
            if line is not number
            and id(line) not in merged
            and _is_bold_line(line)
            and abs(line.bbox.y0 - number.bbox.y0) <= _SPLIT_BASELINE_TOLERANCE_PT
            and abs(line.bbox.y1 - number.bbox.y1) <= _SPLIT_BASELINE_TOLERANCE_PT
            and 0 <= line.bbox.x0 - number.bbox.x1 <= _SPLIT_MAX_GAP_PT
            and line.text.strip()
            and not line.text.strip()[0].isdigit()
        ]
        if not candidates or (require_unique_title and len(candidates) != 1):
            continue
        title = min(candidates, key=lambda line: line.bbox.x0)
        merged[id(title)] = PdfTextLine(
            spans=[*number.spans, *title.spans],
            bbox=_union_bbox(number.bbox, title.bbox),
            # Rebuild word spaces from span geometry: these PDFs often omit
            # whitespace spans, which concatenates the title's words.
            text=f"{number.text.strip()} {join_content_span_texts(title.spans).strip()}",
            line_dir=title.line_dir,
            wmode=title.wmode,
        )
    return merged


def _single_run_subtitles(
    document: PdfDocument, proper_nouns: frozenset[str],
) -> list[AuditFinding]:
    """Check a detached Level 3 number followed by a title in one bold PDF run."""
    from njit_auditor.rules.pdf_headings import find_body_start_page
    from njit_auditor.rules.pdf_toc_alignment import detect_toc_like_pages, extract_toc_entry_lines

    start = find_body_start_page(document)
    if start is None:
        return []
    listed: dict[int, set[str]] = {}
    for context in detect_toc_like_pages(document):
        if context.page_type != "table_of_contents" or context.page.page_number >= start:
            continue
        for entry in extract_toc_entry_lines(context):
            folio = entry.page_number_token
            if ":" in entry.cleaned_text and folio and re.fullmatch(r"[1-9]\d{0,3}", folio):
                label = "".join(entry.cleaned_text.split()).removesuffix(folio).rstrip(".")
                listed.setdefault(start + int(folio) - 1, set()).add(label.casefold())

    findings = []
    for page in document.pages:
        titles = listed.get(page.page_number)
        if not titles or _page_has_any_heading(page, _SKIP_HEADINGS | _TOC_LIST_HEADINGS):
            continue
        for line in _split_number_headings(page, require_unique_title=True).values():
            if "".join(line.text.split()).casefold() not in titles:
                continue
            finding = _single_run_subtitle_initial(page, line, proper_nouns)
            if finding is not None:
                findings.append(finding)
    return findings


def _single_run_subtitle_initial(
    page: PdfPage, line: PdfTextLine, proper_nouns: frozenset[str],
) -> AuditFinding | None:
    # Restrict this path to a number and a single title span. A word already
    # extracted as its own span has its own box and needs no reconstruction.
    match = _L3_RE.fullmatch(line.text)
    if not match or len(line.spans) != 2 or not _is_qualified_heading(match[2]):
        return None
    number, title = line.spans
    bounds = title.char_x_bounds
    if (
        not number.bold or not title.bold or line.line_dir != (1.0, 0.0)
        or not bounds or len(bounds) != len(title.text) or title.text.count(":") != 1
    ):
        return None
    # A parenthetical text label can precede the colon. Exclude numerical
    # ratios and expressions containing mathematical operators.
    prefix, subtitle = title.text.split(":")
    if not (prefix[-1:].isalpha() or re.search(r"\s\([A-Za-z]+(?: [A-Za-z]+)*\)$", prefix)):
        return None
    # A single letter can be a variable, even inside an otherwise plain heading.
    initial = re.match(r"\s+([a-z][a-z]+)\s+\S", subtitle)
    if not initial or is_minor_word(initial[1]) or initial[1] in proper_nouns:
        return None
    if not any(
        issue["reason"] == "word_after_separator_requires_capital" and issue["word"] == initial[1]
        for issue in check_njit_title_case_phrase(title.text, protected_words=proper_nouns)
    ):
        return None
    offset = len(prefix) + 1
    left = bounds[offset + initial.start(1)][0]
    right = bounds[offset + initial.end(1) - 1][1]
    if not left < right:
        return None
    fix = "Capitalize the first word after the colon. Keep the rest in sentence case."
    finding = _finding(
        page.page_number, issue_type="level3_subtitle_initial_lowercase",
        inferred_level="3", heading_pattern=match[1],
        message="The subtitle in this Level 3 heading starts with a lowercase letter.",
        expected_or_reason=fix, line_preview="", confidence="medium", source_q_rule_id="Q051",
        bbox=BBox(x0=left, x1=right, y0=title.bbox.y0, y1=title.bbox.y1),
    )
    finding.details["suggested_fix"] = fix
    return finding
