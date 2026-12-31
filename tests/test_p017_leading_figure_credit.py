"""Leading source credits repeated in figure lists."""

from pathlib import Path

import pymupdf
import pytest

from njit_auditor.models import AuditFinding
from njit_auditor.pdf_layout import load_pdf_layout
from njit_auditor.polished_comments import build_polished_comment
from njit_auditor.rules.pdf_captions import check_pdf_captions


def _paired(
    tmp_path: Path,
    prefix: str,
    *,
    listed: str | None = None,
    reference_count: int = 1,
    duplicate: bool = False,
    split: bool = False,
    wrapped: bool = False,
    number: str = "1.1",
    in_memory: bool = False,
) -> list[AuditFinding]:
    path = tmp_path / "credits.pdf"
    title = "Regional temperature measurements."
    with pymupdf.open() as pdf:
        for _ in range(8):
            pdf.new_page(width=612, height=792)
        listing = pdf[0]
        listing.insert_text((210, 90), "LIST OF FIGURES", fontname="Times-Bold", fontsize=14)
        row = number + "   " + (listed if listed is not None else prefix + " " + title)
        if wrapped:
            listing.insert_text((108, 150), "1.1   From [4]. Regional tem-", fontsize=12)
            listing.insert_text((135, 164), "perature measurements. .............. 3", fontsize=12)
        else:
            listing.insert_text((108, 150), row + " .............. 3", fontsize=12)
        listing.insert_text((108, 180), "1.2  Other results ................ 4", fontsize=12)
        if duplicate:
            listing.insert_text((108, 210), row + " .............. 5", fontsize=12)
        pdf[1].insert_text((108, 160), "CHAPTER 1 Introduction", fontsize=14)
        body = pdf[2]
        body.insert_text((108, 350), "Figure 1.1", fontname="Times-Bold", fontsize=12)
        if split:
            body.insert_text((165, 350), "From", fontsize=12)
            body.insert_text((197, 350), prefix[5:], fontsize=12, fontname="Times-Roman")
            body.insert_text((218, 350), title, fontsize=12)
        else:
            body.insert_text((165, 350), prefix + " " + title, fontsize=12)
        pdf[6].insert_text((260, 90), "REFERENCES", fontsize=12)
        for n in range(reference_count):
            pdf[6].insert_text((108, 145 + n * 24), "[4] Example reference.", fontsize=12)
        pdf.save(path)
    document = load_pdf_layout(path.read_bytes() if in_memory else str(path))
    return [
        f for f in check_pdf_captions(document)
        if f.details["issue_type"] == "caption_source_repeated_in_list"
    ]


@pytest.mark.parametrize(
    ("prefix", "split"), [("From [4].", True), ("From [4],", True), ("From [4],", False)],
)
def test_opening_credit_in_merged_list_and_split_caption(
    tmp_path: Path, prefix: str, split: bool,
) -> None:
    findings = _paired(tmp_path, prefix, split=split)
    assert sorted(f.page for f in findings if f.page) == [1, 3]
    for finding in findings:
        assert finding.rule_id == "P017"
        assert "If this is a source credit" in finding.details["suggested_fix"]
        assert "below the figure description" in finding.details["suggested_fix"]
        assert "omit" in finding.details["suggested_fix"]
        comment = build_polished_comment(
            rule_id="P017", page=finding.page, details=finding.details,
        )
        assert "opening" in comment.lower()
        assert "final" not in comment.lower()
        assert "Regional" not in str(finding.details)
        left, _, right, _ = map(float, finding.details["bbox"].split(","))
        assert 35 < right - left < 55
        assert left == pytest.approx(165 if finding.page == 3 else 135, abs=3)


@pytest.mark.parametrize("prefix", [
    "From [4] to [5].", "From [4] to the coast.", "Results from [4].",
    "From [4], with [5].", "Adapted in [4].", "From [4-6].",
])
def test_non_credit_and_ambiguous_openings(tmp_path: Path, prefix: str) -> None:
    assert not _paired(tmp_path, prefix)


@pytest.mark.parametrize("listed", [
    "From [5]. Regional temperature measurements.",
    "From [4]. Regional moisture measurements.",
    "Regional temperature measurements.",
    "From [4]. Regional tem- perature measurements.",
])
def test_unrelated_or_differently_worded_list(tmp_path: Path, listed: str) -> None:
    assert not _paired(tmp_path, "From [4].", listed=listed, split=True)


@pytest.mark.parametrize("count", [0, 2])
def test_opening_credit_needs_unique_reference(tmp_path: Path, count: int) -> None:
    assert not _paired(tmp_path, "From [4].", reference_count=count, split=True)


def test_opening_credit_needs_unique_list_entry(tmp_path: Path) -> None:
    assert not _paired(tmp_path, "From [4].", duplicate=True, split=True)


def test_join_hyphen_only_at_wrapped_entry_boundary(tmp_path: Path) -> None:
    findings = _paired(tmp_path, "From [4].", split=True, wrapped=True)
    assert sorted(f.page for f in findings if f.page) == [1, 3]


def test_different_figure_number_is_not_a_pair(tmp_path: Path) -> None:
    assert not _paired(tmp_path, "From [4],", number="2.1")


def test_opening_credit_in_uploaded_bytes(tmp_path: Path) -> None:
    findings = _paired(tmp_path, "From [4],", in_memory=True)
    assert sorted(f.page for f in findings if f.page) == [1, 3]
