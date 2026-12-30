"""Inter-entry warnings require evidence of single and double spacing on the page."""

import pytest
from test_rules.test_r036_production_page_relative_spacing import _line, _make_doc

from njit_auditor.rules.pdf_toc_list_entry_spacing import check_pdf_toc_list_entry_spacing
from njit_auditor.rules.r036_production_page_relative_spacing import (
    run_r036_production,
)


def _spacing_doc(section="table_of_contents", tight_index=3, count=8, tight_pitch=12):
    prefix = {
        "table_of_contents": "1.",
        "list_of_tables": "Table 1.",
        "list_of_figures": "Figure 1.",
    }[section]
    y = 150.0
    lines = []
    for i in range(count):
        if i:
            y += tight_pitch if i == tight_index else 24
        lines.append(
            _line(f"{prefix}{i + 1} Synthetic Entry Title ......... {10 + i}", y, height=10)
        )
    return _make_doc({1: lines}, page_type=section)


@pytest.mark.parametrize("section", ["table_of_contents", "list_of_tables", "list_of_figures"])
def test_font_height_fallback_alone_does_not_establish_single_spacing(section):
    doc = _spacing_doc(section)
    findings, _ = run_r036_production(doc, reporting_gate="strong_multi_signal")
    assert findings
    assert all(f.rule_id == "P036" for f in findings)
    assert check_pdf_toc_list_entry_spacing(doc) == []

@pytest.mark.parametrize("height", [12, 16])
@pytest.mark.parametrize("gap,neighbor,expected", [(14, 28, 1), (28, 28, 0), (14, 20, 0)])
def test_wrapped_entry_with_two_measured_peer_gaps(gap, neighbor, expected, height):
    doc = _make_doc({1: [
        _line("1.1 First entry ......... 2", 150),
        _line("1.2 Second entry with a long title", 178),
        _line("continued on another line ......... 4", 192, x0=142, height=height),
        _line("1.3 Third entry ......... 5", 192 + gap),
        _line("1.4 Fourth entry ......... 7", 192 + gap + neighbor),
    ]})
    findings = check_pdf_toc_list_entry_spacing(doc)
    assert len(findings) == expected
    if expected:
        finding, = findings
        assert finding.details["entry_pair_index"] == "1"
        assert finding.details["required_gap_points"] == "28.0"
        assert finding.details["gap_ratio"] == "0.50"
        assert finding.details["bbox"]
        assert "1.2 Second entry" in finding.details["previous_entry_preview"]
        if height > gap:
            assert len(finding.details["highlight_bboxes"].split(" | ")) == 2

@pytest.mark.parametrize("target", [0, 2])
@pytest.mark.parametrize("gap,expected", [(14, 1), (28, 0)])
def test_edge_pair_with_two_adjacent_peer_gaps(target, gap, expected):
    rows = []
    y = 150
    for i in range(4):
        if i == 1:
            rows.append(_line("1.2 Second entry with a long title", y))
            y += 14
            rows.append(_line("continued on another line ......... 2", y, x0=142))
        else:
            rows.append(_line(f"1.{i+1} Synthetic Entry ......... {i+1}", y))
        y += gap if i == target else 28
    findings = check_pdf_toc_list_entry_spacing(_make_doc({1: rows}))
    assert [int(f.details["entry_pair_index"]) for f in findings] == ([target] if expected else [])
