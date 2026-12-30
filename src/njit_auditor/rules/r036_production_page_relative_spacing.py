"""Classify inter-entry spacing against the local page rhythm.

Production reports a single-spaced peer gap when an observed wrap pitch
and the gaps immediately before and after it corroborate the measurement.
"""

from __future__ import annotations

import math
from enum import Enum

from njit_auditor.pdf_models import PdfDocument
from njit_auditor.rules.pdf_toc_alignment import detect_toc_like_pages
from njit_auditor.rules.pdf_toc_list_entry_spacing import (
    FALLBACK_LINE_HEIGHT_PT,
    _classify_entry_level,
    _group_lines_into_entries,
    _internal_wrap_pitches_by_role,
    _is_exempt_structural_transition,
    _local_single_line_pitch_pt,
)
from njit_auditor.rules.pdf_toc_list_wrapped_spacing import (
    _collect_entry_region_lines,
    _estimate_line_height,
    _has_intervening_page_number_line,
)
from njit_auditor.toc_list_student_preview import sanitize_toc_list_entry_preview

# Minimum number of eligible inter-entry gaps on a page before page-local
# rhythm can be modeled. Below this the page is too sparse to make a
# reliable page-relative decision, so the policy abstains.
MIN_PAGE_GAPS_FOR_PAGE_MODEL = 5
# A candidate is "materially tighter than its reliable local rhythm" only
# when its pitch is at or below this fraction of the median clean-neighbor
# pitch. This is the diagnostic neighbor floor, promoted as the
# suppression/abstention boundary.
NEIGHBOR_RELATIVE_FLOOR = 0.72
# A neighbor is a trustworthy "normal rhythm" reference only when its pitch
# is at least this fraction of the neighbor median (guards against a
# baseline built from a single tight outlier).
NORMAL_NEIGHBOR_FLOOR = 0.90
# Continuation-indent geometry: a single-line LOF/LOT entry whose first
# visual line starts at least this far (pt) right of the page's
# entry-number column is a reassembly artifact and triggers abstention.
CONTINUATION_INDENT_OFFSET_PT = 12.0
# A wrapped entry's physical lines are contiguous when their baselines stay
# within this tolerance; larger spans indicate extraction detached a line.
WRAP_Y0_TOLERANCE_PT = 2.0

# ---------------------------------------------------------------------------
# Alternative policies remain available for reproducing historical evaluations.
PRODUCTION_REPORTING_GATE = "measured_peer_spacing"
# Relative tolerance for comparing baseline pitches from the same page.
PITCH_TOLERANCE = 0.10

STRONG_LOCAL_ANOMALY_FLOOR = 0.65
STRONG_PAGE_TAIL_PERCENTILE = 0.05
STRONG_MIN_TWO_SIDED_NEIGHBORS = 2
STRONG_ABSOLUTE_MIN_PITCH_RATIO = 0.85


class ProductionOutcome(str, Enum):
    """The three production R036 outcomes. Only REPORT emits a finding."""

    SUPPRESS = "SUPPRESS"
    ABSTAIN = "ABSTAIN"
    REPORT = "REPORT"


class AbstainReason(str, Enum):
    SPARSE_PAGE = "sparse_page"
    RECONSTRUCTION_UNCERTAINTY = "reconstruction_uncertainty"
    UNRELIABLE_NEIGHBORHOOD = "unreliable_neighborhood"


class ReportReason(str, Enum):
    MEASURED_PEER_SPACING = "measured_peer_spacing"
    STRONG_MULTI_SIGNAL_ANOMALY = "strong_multi_signal_anomaly"


class CandidateOutcome:
    """A candidate gap's production classification.

    ``outcome`` is one of :class:`ProductionOutcome`. ``abstain_reason`` is
    set only when ``outcome`` is ``ABSTAIN``; ``report_reason`` only when
    ``outcome`` is ``REPORT``. Internal detail (scores, neighbor counts) is
    carried for diagnostics/tests but is never emitted to students.
    """

    __slots__ = (
        "outcome",
        "abstain_reason",
        "report_reason",
        "entry_pair_index",
        "pitch_pt",
        "local_single_line_pitch_pt",
        "normalized_ratio",
        "neighbor_median_pt",
        "local_ratio",
        "clean_neighbor_count",
        "page_gap_count",
    )

    def __init__(
        self,
        outcome: ProductionOutcome,
        *,
        entry_pair_index: int,
        pitch_pt: float,
        local_single_line_pitch_pt: float,
        normalized_ratio: float,
        abstain_reason: AbstainReason | None = None,
        report_reason: ReportReason | None = None,
        neighbor_median_pt: float | None = None,
        local_ratio: float | None = None,
        clean_neighbor_count: int = 0,
        page_gap_count: int = 0,
    ) -> None:
        self.outcome = outcome
        self.abstain_reason = abstain_reason
        self.report_reason = report_reason
        self.entry_pair_index = entry_pair_index
        self.pitch_pt = pitch_pt
        self.local_single_line_pitch_pt = local_single_line_pitch_pt
        self.normalized_ratio = normalized_ratio
        self.neighbor_median_pt = neighbor_median_pt
        self.local_ratio = local_ratio
        self.clean_neighbor_count = clean_neighbor_count
        self.page_gap_count = page_gap_count

    def is_finding(self) -> bool:
        return self.outcome is ProductionOutcome.REPORT


def _wraps(entry: list) -> bool:
    if len(entry) < 2:
        return False
    y0s = [line.bbox.y0 for line in entry]
    return max(y0s) - min(y0s) > WRAP_Y0_TOLERANCE_PT


def _entry_text(entry: list) -> str:
    return sanitize_toc_list_entry_preview(" ".join(line.text for line in entry), max_len=220)


def _is_reconstructed_single_line_entry(
    section_type: str, first_x0: float, page_number_column: float
) -> bool:
    """A single-line LOF/LOT entry whose first visual line starts at the
    caption-continuation indent (right of the page's entry-number column) is
    a reassembly artifact: its true first line was detached by extraction and
    a continuation line was reattached as the entry start. Such entries make
    the measured gap a reconstruction artifact, so the policy abstains."""
    if section_type not in {"list_of_figures", "list_of_tables"}:
        return False
    return first_x0 >= page_number_column + CONTINUATION_INDENT_OFFSET_PT


def _clean_neighbor_pitches(
    page_candidates: list[dict], index: int
) -> list[float]:
    """Nearest clean, non-lower-tail neighbor pitches on each side.

    A neighbor is clean when it does not touch a wrapped entry (LOF/LOT) and
    is not itself a lower-tail point that would drag the baseline down. TOC
    pages use the original fixed window (offsets -2..2 excluding the
    candidate) because their wrapped headings are common and legitimate and
    the fixed window was already validated against the reviewed TOC false
    positives."""
    section_type = page_candidates[index]["section_type"]
    if section_type == "table_of_contents":
        return [
            page_candidates[i]["pitch_pt"]
            for i in (index - 2, index - 1, index + 1, index + 2)
            if 0 <= i < len(page_candidates)
        ]

    other_clean = [
        c["pitch_pt"]
        for i, c in enumerate(page_candidates)
        if i != index and not (c["previous_wraps"] or c["next_wraps"])
    ]
    reference = _median(other_clean) if other_clean else None

    def _is_lower_tail(j: int) -> bool:
        if reference is None or reference <= 0:
            return False
        return page_candidates[j]["pitch_pt"] <= NEIGHBOR_RELATIVE_FLOOR * reference

    neighbors: list[float] = []
    for direction in (-1, 1):
        found = False
        for offset in range(1, len(page_candidates)):
            j = index + direction * offset
            if not 0 <= j < len(page_candidates):
                break
            neighbor = page_candidates[j]
            if neighbor["previous_wraps"] or neighbor["next_wraps"]:
                continue
            if _is_lower_tail(j):
                continue
            neighbors.append(neighbor["pitch_pt"])
            found = True
            break
        if not found:
            for offset in range(1, len(page_candidates)):
                j = index + direction * offset
                if 0 <= j < len(page_candidates):
                    neighbors.append(page_candidates[j]["pitch_pt"])
                    break
    return neighbors


def _median(values: list[float]) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    n = len(ordered)
    mid = n // 2
    if n % 2 == 1:
        return ordered[mid]
    return (ordered[mid - 1] + ordered[mid]) / 2.0


def _rank_percentile(values: list[float], value: float) -> float:
    if len(values) <= 1:
        return 1.0
    below = sum(1 for item in values if item < value)
    equal = sum(1 for item in values if item == value)
    midpoint_rank = below + ((equal + 1) / 2)
    return (midpoint_rank - 1) / (len(values) - 1)


def _has_single_spaced_peer_gap(page_candidates: list[dict], index: int) -> bool:
    """Compare against two contiguous peer gaps, including at the page edges."""
    if len(page_candidates) < 3:
        return False
    start = max(0, min(index - 1, len(page_candidates) - 3))
    window = page_candidates[start:start + 3]
    current = page_candidates[index]
    pitch = current["local_single_line_pitch_pt"]
    if not current["has_same_role_wrap"] or not math.isclose(
        current["pitch_pt"], pitch, rel_tol=PITCH_TOLERANCE
    ):
        return False
    level = current["previous_level"]
    for offset, pair in enumerate(window, start=start - index):
        if (
            pair["entry_pair_index"] != current["entry_pair_index"] + offset
            or level == "unknown"
            or pair["previous_level"] != level
            or pair["next_level"] != level
            or pair["previous_entry_is_reconstructed"]
            or pair["next_entry_is_reconstructed"]
        ):
            return False
    return all(
        math.isclose(pair["pitch_pt"], 2 * pitch, rel_tol=PITCH_TOLERANCE)
        for pair in window if pair is not current
    )


def _evaluate_candidate(
    candidate: dict,
    page_candidates: list[dict],
    index: int,
    reporting_gate: str,
) -> CandidateOutcome:
    """Classify one candidate gap under the production policy."""
    page_gap_count = len(page_candidates)

    # Gate 1: structural reliability. A reconstructed entry (continuation
    # line reattached as an entry start) makes the gap a reconstruction
    # artifact -> abstain.
    if candidate["previous_entry_is_reconstructed"]:
        return CandidateOutcome(
            ProductionOutcome.ABSTAIN,
            entry_pair_index=candidate["entry_pair_index"],
            pitch_pt=candidate["pitch_pt"],
            local_single_line_pitch_pt=candidate["local_single_line_pitch_pt"],
            normalized_ratio=candidate["normalized_ratio"],
            abstain_reason=AbstainReason.RECONSTRUCTION_UNCERTAINTY,
            page_gap_count=page_gap_count,
        )

    if reporting_gate == "measured_peer_spacing" and _has_single_spaced_peer_gap(
        page_candidates, index
    ):
        return CandidateOutcome(
            ProductionOutcome.REPORT,
            entry_pair_index=candidate["entry_pair_index"],
            pitch_pt=candidate["pitch_pt"],
            local_single_line_pitch_pt=candidate["local_single_line_pitch_pt"],
            normalized_ratio=candidate["normalized_ratio"],
            report_reason=ReportReason.MEASURED_PEER_SPACING,
            clean_neighbor_count=2,
            page_gap_count=page_gap_count,
        )

    # Gate 2: page-context sufficiency. Too few eligible gaps -> abstain
    # (never fall back to an absolute threshold).
    if page_gap_count < MIN_PAGE_GAPS_FOR_PAGE_MODEL:
        return CandidateOutcome(
            ProductionOutcome.ABSTAIN,
            entry_pair_index=candidate["entry_pair_index"],
            pitch_pt=candidate["pitch_pt"],
            local_single_line_pitch_pt=candidate["local_single_line_pitch_pt"],
            normalized_ratio=candidate["normalized_ratio"],
            abstain_reason=AbstainReason.SPARSE_PAGE,
            page_gap_count=page_gap_count,
        )

    neighbors = _clean_neighbor_pitches(page_candidates, index)
    neighbor_median = _median(neighbors)
    if neighbor_median is None or neighbor_median <= 0 or len(neighbors) < 2:
        return CandidateOutcome(
            ProductionOutcome.ABSTAIN,
            entry_pair_index=candidate["entry_pair_index"],
            pitch_pt=candidate["pitch_pt"],
            local_single_line_pitch_pt=candidate["local_single_line_pitch_pt"],
            normalized_ratio=candidate["normalized_ratio"],
            abstain_reason=AbstainReason.UNRELIABLE_NEIGHBORHOOD,
            page_gap_count=page_gap_count,
            clean_neighbor_count=len(neighbors),
        )

    local_ratio = candidate["pitch_pt"] / neighbor_median
    has_normal_neighbor = max(neighbors) / neighbor_median >= NORMAL_NEIGHBOR_FLOOR

    # Gate 3: normal-rhythm suppression. Not materially tighter than the
    # reliable local rhythm (and a normal neighbor exists) -> suppress.
    if local_ratio > NEIGHBOR_RELATIVE_FLOOR or not has_normal_neighbor:
        return CandidateOutcome(
            ProductionOutcome.SUPPRESS,
            entry_pair_index=candidate["entry_pair_index"],
            pitch_pt=candidate["pitch_pt"],
            local_single_line_pitch_pt=candidate["local_single_line_pitch_pt"],
            normalized_ratio=candidate["normalized_ratio"],
            neighbor_median_pt=neighbor_median,
            local_ratio=local_ratio,
            clean_neighbor_count=len(neighbors),
            page_gap_count=page_gap_count,
        )

    # The candidate is materially tighter than its reliable local rhythm.
    # Only the historical comparator also reports without a measured wrap pitch.
    if reporting_gate != "strong_multi_signal":
        return CandidateOutcome(
            ProductionOutcome.ABSTAIN,
            entry_pair_index=candidate["entry_pair_index"],
            pitch_pt=candidate["pitch_pt"],
            local_single_line_pitch_pt=candidate["local_single_line_pitch_pt"],
            normalized_ratio=candidate["normalized_ratio"],
            abstain_reason=AbstainReason.UNRELIABLE_NEIGHBORHOOD,
            neighbor_median_pt=neighbor_median,
            local_ratio=local_ratio,
            clean_neighbor_count=len(neighbors),
            page_gap_count=page_gap_count,
        )

    # Strong multi-signal gate (Designs 1-3 comparator; not selected).
    page_pitches = [c["pitch_pt"] for c in page_candidates]
    page_tail = _rank_percentile(page_pitches, candidate["pitch_pt"])
    two_sided = (
        len([n for n in neighbors if n >= candidate["pitch_pt"]])
        >= STRONG_MIN_TWO_SIDED_NEIGHBORS
    )
    absolute_ok = (
        candidate["pitch_pt"]
        >= STRONG_ABSOLUTE_MIN_PITCH_RATIO * candidate["local_single_line_pitch_pt"]
    )
    if (
        local_ratio <= STRONG_LOCAL_ANOMALY_FLOOR
        and page_tail <= STRONG_PAGE_TAIL_PERCENTILE
        and two_sided
        and absolute_ok
    ):
        return CandidateOutcome(
            ProductionOutcome.REPORT,
            entry_pair_index=candidate["entry_pair_index"],
            pitch_pt=candidate["pitch_pt"],
            local_single_line_pitch_pt=candidate["local_single_line_pitch_pt"],
            normalized_ratio=candidate["normalized_ratio"],
            report_reason=ReportReason.STRONG_MULTI_SIGNAL_ANOMALY,
            neighbor_median_pt=neighbor_median,
            local_ratio=local_ratio,
            clean_neighbor_count=len(neighbors),
            page_gap_count=page_gap_count,
        )
    return CandidateOutcome(
        ProductionOutcome.ABSTAIN,
        entry_pair_index=candidate["entry_pair_index"],
        pitch_pt=candidate["pitch_pt"],
        local_single_line_pitch_pt=candidate["local_single_line_pitch_pt"],
        normalized_ratio=candidate["normalized_ratio"],
        abstain_reason=AbstainReason.UNRELIABLE_NEIGHBORHOOD,
        neighbor_median_pt=neighbor_median,
        local_ratio=local_ratio,
        clean_neighbor_count=len(neighbors),
        page_gap_count=page_gap_count,
    )


def classify_r036_spacing_candidates(
    pdf_document: PdfDocument,
    *,
    document_name: str = "",
    reporting_gate: str = PRODUCTION_REPORTING_GATE,
) -> list[dict]:
    """Run the production page-relative R036 policy over every eligible gap.

    Returns one record per candidate gap with its :class:`CandidateOutcome`
    plus the geometry needed to build a finding (if REPORT). This is the
    decision core; :func:`run_r036_production` wraps it into findings.
    """
    records: list[dict] = []
    for context in detect_toc_like_pages(pdf_document):
        lines = _collect_entry_region_lines(context)
        entries = _group_lines_into_entries(lines, context.page_type)
        if len(entries) < 2:
            continue

        page_fallback_height = _estimate_line_height(lines[0], lines[0]) or FALLBACK_LINE_HEIGHT_PT
        heading_pitches, entry_pitches = _internal_wrap_pitches_by_role(entries, context.page_type)
        page_candidates: list[dict] = []

        for pair_index, (previous_entry, next_entry) in enumerate(zip(entries, entries[1:])):
            last_line = previous_entry[-1]
            first_line = next_entry[0]
            if _has_intervening_page_number_line(context, last_line, first_line):
                continue

            prev_level = _classify_entry_level(previous_entry[0].text, context.page_type)
            next_level = _classify_entry_level(next_entry[0].text, context.page_type)
            if _is_exempt_structural_transition(prev_level, next_level):
                continue

            pitch_pt = first_line.bbox.y0 - last_line.bbox.y0
            if pitch_pt <= 0:
                continue

            local_single_line_pitch = _local_single_line_pitch_pt(
                prev_level, heading_pitches, entry_pitches, page_fallback_height
            )
            if local_single_line_pitch <= 0:
                continue

            page_candidates.append(
                {
                    "entry_pair_index": pair_index,
                    "previous_entry": _entry_text(previous_entry),
                    "next_entry": _entry_text(next_entry),
                    "previous_level": prev_level,
                    "next_level": next_level,
                    "previous_wraps": _wraps(previous_entry),
                    "next_wraps": _wraps(next_entry),
                    "previous_first_x0": previous_entry[0].bbox.x0,
                    "previous_entry_line_count": len(previous_entry),
                    "next_first_x0": next_entry[0].bbox.x0,
                    "next_entry_line_count": len(next_entry),
                    "has_same_role_wrap": bool(
                        heading_pitches if prev_level == "toc_level_1" else entry_pitches
                    ),
                    "last_line": last_line,
                    "first_line": first_line,
                    "pitch_pt": pitch_pt,
                    "local_single_line_pitch_pt": local_single_line_pitch,
                    "normalized_ratio": pitch_pt / local_single_line_pitch,
                    "section_type": context.page_type,
                    "page_number": context.page.page_number,
                }
            )

        if not page_candidates:
            continue

        page_number_column = min(
            c["previous_first_x0"] for c in page_candidates
        )
        for candidate in page_candidates:
            candidate["previous_entry_is_reconstructed"] = (
                candidate["previous_entry_line_count"] == 1
                and _is_reconstructed_single_line_entry(
                    context.page_type, candidate["previous_first_x0"], page_number_column
                )
            )

            candidate["next_entry_is_reconstructed"] = (
                candidate["next_entry_line_count"] == 1
                and _is_reconstructed_single_line_entry(
                    context.page_type, candidate["next_first_x0"], page_number_column
                )
            )

        for index, candidate in enumerate(page_candidates):
            outcome = _evaluate_candidate(candidate, page_candidates, index, reporting_gate)
            records.append({**candidate, "outcome": outcome})
    return records


def run_r036_production(
    pdf_document: PdfDocument,
    *,
    reporting_gate: str | None = None,
) -> tuple[list, list[dict]]:
    """Produce production R036 findings under the page-relative policy.

    Returns ``(findings, records)`` where ``records`` is the full
    per-candidate classification and findings contains one item per report.
    """
    records = classify_r036_spacing_candidates(
        pdf_document, reporting_gate=reporting_gate or PRODUCTION_REPORTING_GATE
    )

    findings = [
        _build_finding(record)
        for record in records
        if record["outcome"].outcome is ProductionOutcome.REPORT
    ]
    return findings, records


def _build_finding(record: dict):
    from njit_auditor.models import AuditFinding, Severity
    from njit_auditor.pdf_models import format_bbox_detail
    from njit_auditor.rules.pdf_toc_list_entry_spacing import (
        ISSUE_TYPE_BY_SECTION,
        SOURCE_Q_RULE_IDS_BY_SECTION,
    )
    from njit_auditor.toc_list_student_preview import gap_bbox_between_boxes

    section_type = record["section_type"]
    issue_type = ISSUE_TYPE_BY_SECTION[section_type]
    last_line = record["last_line"]
    first_line = record["first_line"]
    previous_preview = sanitize_toc_list_entry_preview(record["previous_entry"])
    next_preview = sanitize_toc_list_entry_preview(record["next_entry"])
    gap_bbox = gap_bbox_between_boxes(last_line.bbox, first_line.bbox)
    local_single_line_pitch = record["local_single_line_pitch_pt"]
    details: dict[str, str] = {
        "page_number": str(record["page_number"]),
        "section_type": section_type,
        "issue_type": issue_type,
        "entry_pair_index": str(record["entry_pair_index"]),
        "gap_points": f"{record['pitch_pt']:.1f}",
        "required_gap_points": f"{local_single_line_pitch * 2.0:.1f}",
        "local_single_line_pitch_points": f"{local_single_line_pitch:.1f}",
        "gap_ratio": f"{record['pitch_pt'] / (2.0 * local_single_line_pitch):.2f}",
        "triage_tier": "high",
        "confidence": "medium",
        "source_q_rule_ids": SOURCE_Q_RULE_IDS_BY_SECTION[section_type],
    }
    if previous_preview:
        details["previous_entry_preview"] = previous_preview
    if next_preview:
        details["next_entry_preview"] = next_preview
    if gap_bbox is not None:
        details["bbox"] = format_bbox_detail(gap_bbox)
    else:
        # Overlapping glyph boxes leave no whitespace rectangle. Mark the two
        # physical rows defining the measured gap.
        details["bbox"] = format_bbox_detail(first_line.bbox)
        details["highlight_bboxes"] = " | ".join(
            format_bbox_detail(line.bbox) for line in (last_line, first_line)
        )
    return AuditFinding(
        rule_id="P036",
        severity=Severity.WARNING,
        page=record["page_number"],
        message=(
            "Consecutive TOC/List entries appear to have insufficient "
            "inter-entry vertical spacing."
        ),
        details=details,
    )
