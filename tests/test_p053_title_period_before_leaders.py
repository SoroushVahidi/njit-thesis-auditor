"""Separate a table title's punctuation from the first dot of its leader."""

import pymupdf
import pytest

from njit_auditor.pdf_layout import load_pdf_layout
from njit_auditor.report_outputs import audit_findings_to_json_dict
from njit_auditor.rules.pdf_lot_terminal_period import check_pdf_lot_terminal_period


def _list_pdf(
    title: str = "Table 1 Synthetic Results.",
    leaders: tuple[float, ...] = (280, 294, 308),
    *,
    heading: str = "LIST OF TABLES",
    annotated: bool = False,
) -> bytes:
    with pymupdf.open() as source:
        page = source.new_page(width=612, height=792)
        page.insert_text((225, 96), heading, fontname="tibo", fontsize=12)
        rows = [
            (title, leaders),
            ("Table 2 Synthetic Control", (280, 294, 308)),
            ("Table 3 Synthetic Control", (280, 294, 308)),
            ("Table 4 Synthetic Control", (280, 294, 308)),
            ("Table 5 Existing Period.", ()),
        ]
        for index, (text, dots) in enumerate(rows):
            y = 150 + 25 * index
            page.insert_text((108, y), text, fontname="tiro", fontsize=12)
            for x in dots:
                page.insert_text((x, y), ".", fontname="tiro", fontsize=12)
            page.insert_text((528, y), str(10 + index), fontname="tiro", fontsize=12)
        if annotated:
            page.add_highlight_annot(page.search_for("Synthetic Results."))
        return source.tobytes()


@pytest.mark.parametrize("leaders", [(308,), (280, 294, 308)])
@pytest.mark.parametrize("annotated", [False, True])
def test_period_ends_title_run_before_independent_leaders(
    leaders: tuple[float, ...], annotated: bool,
) -> None:
    data = _list_pdf(leaders=leaders, annotated=annotated)
    findings = check_pdf_lot_terminal_period(load_pdf_layout(data))
    assert [f.details["entry_index"] for f in findings] == ["0", "4"]
    added = findings[0]
    assert added.rule_id == "P053" and added.details["source_q_rule_id"] == "Q065"
    assert added.details["issue_type"] == "lot_entry_has_terminal_period"
    left, _, right, _ = map(float, added.details["bbox"].split(","))
    with pymupdf.open(stream=data, filetype="pdf") as source:
        period = source[0].search_for(".")[0]
        assert (left, right) == pytest.approx((period.x0, period.x1), abs=0.1)
    assert right < float(added.details["highlight_right_limit"]) == leaders[0]
    report = audit_findings_to_json_dict(findings, {"audit_type": "pdf"})
    assert report["findings"][0]["student_visible_problem"]


@pytest.mark.parametrize("title", [
    "Table 1 Synthetic Results",
    "Table 1 Synthetic Results. . . .",
    "Table 1 Synthetic Results......",
    "Table 1 Synthetic Dr. Example",
    "Table 1 Sources et al.",
    "Table 1 Data for the U.S.",
])
def test_visual_dots_and_abbreviations_do_not_create_a_new_warning(title: str) -> None:
    findings = check_pdf_lot_terminal_period(load_pdf_layout(_list_pdf(title)))
    assert [f.details["entry_index"] for f in findings] == ["4"]


def test_first_grid_dot_touching_title_is_a_separate_source_run() -> None:
    title = "Table 1 Synthetic Results"
    end = 108 + pymupdf.get_text_length(title, fontname="tiro", fontsize=12)
    data = _list_pdf(title, (end, 280, 294, 308))
    findings = check_pdf_lot_terminal_period(load_pdf_layout(data))
    assert [f.details["entry_index"] for f in findings] == ["4"]


@pytest.mark.parametrize("heading", ["LIST OF FIGURES", "TABLE OF CONTENTS"])
def test_other_lists_are_out_of_scope(heading: str) -> None:
    assert not check_pdf_lot_terminal_period(load_pdf_layout(_list_pdf(heading=heading)))


@pytest.mark.parametrize(("gap", "tight"), [(1.0, True), (1.1, False)])
def test_period_padding_respects_first_leader(gap: float, tight: bool) -> None:
    from njit_auditor.highlight_targeting import parse_highlight_bboxes_from_details
    from njit_auditor.pdf_highlight import NO_RIGHT_PADDING_KIND

    details = {"bbox": "210,140,213,152", "highlight_right_limit": str(213 + gap)}
    (box,) = parse_highlight_bboxes_from_details(details, rule_id="P053")
    assert (getattr(box, "kind", None) == NO_RIGHT_PADDING_KIND) is tight
