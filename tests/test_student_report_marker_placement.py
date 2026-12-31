"""Problem numbers must leave the text and evidence in the combined PDF readable."""

from pathlib import Path

import pymupdf as fitz
import pytest

from njit_auditor.pdf_publication import file_digest, pdf_signature
from njit_auditor.student_pdf_report import build_combined_student_pdf_report


def _finding(number: int) -> dict[str, object]:
    return {
        "problem_number": number, "page": 1, "rule_id": "P064",
        "issue_type_label": "Check the publication date",
        "polished_comment": "Check the year.", "suggested_fix": "Remove the duplicate.",
    }


@pytest.mark.parametrize("rotation", [0, 90, 180, 270])
@pytest.mark.parametrize("targets", [("2020",), ("2020", "2022")])
def test_badges_clear_text_and_each_other(
    tmp_path: Path, rotation: int, targets: tuple[str, ...],
) -> None:
    source = tmp_path / "source.pdf"
    output = tmp_path / "combined.pdf"
    with fitz.open() as doc:
        page = doc.new_page(width=380, height=240)
        for y in (85, 100, 115):
            page.insert_text((55, y), "Study of seasonal trends (2020), revised (2022), in print.")
        page.set_rotation(rotation)
        words = [fitz.Rect(w[:4]) for w in page.get_text("words")]
        boxes = {i: [tuple(page.search_for(t)[1])] for i, t in enumerate(targets, 1)}
        doc.save(source)
    result = build_combined_student_pdf_report(
        source, output, [_finding(i) for i in boxes], boxes_by_problem=boxes,
        file_name="sample.pdf",
    )
    assert result.markers_drawn == result.highlight_boxes_drawn == len(targets)
    with fitz.open(output) as combined:
        page = combined[0]
        badges = [d["rect"] for d in page.get_drawings() if d["fill"] == (1, 1, 1)]
        assert len(badges) == len(targets)
        marks = [a.rect for a in page.annots()]
        assert len(marks) == len(targets)
        for i, badge in enumerate(badges):
            assert badge * page.rotation_matrix in page.rect
            assert all(not badge.intersects(r) for r in words + marks + badges[:i])
            assert f"#{i+1}" in page.get_textbox(badge)


def test_badge_stays_beside_isolated_target_when_space_is_clear(tmp_path: Path) -> None:
    source = tmp_path / "source.pdf"
    output = tmp_path / "combined.pdf"
    with fitz.open() as doc:
        page = doc.new_page()
        page.insert_text((160, 120), "2021")
        box = page.search_for("2021")[0]
        doc.save(source)
    build_combined_student_pdf_report(
        source, output, [_finding(1)], boxes_by_problem={1: [tuple(box)]},
        file_name="sample.pdf",
    )
    with fitz.open(output) as combined:
        (badge,) = [d for d in combined[0].get_drawings() if d["fill"] == (1, 1, 1)]
        assert badge["rect"].x1 == pytest.approx(box.x0 - 3)
        assert badge["rect"].y0 == pytest.approx(box.y0, abs=0.001)


def test_badge_avoids_another_highlight_on_a_textless_row(tmp_path: Path) -> None:
    source = tmp_path / "source.pdf"
    output = tmp_path / "combined.pdf"
    with fitz.open() as doc:
        doc.new_page(width=160, height=100)
        doc.save(source)
    boxes = {1: [(105, 50, 160, 65)], 2: [(70, 50, 100, 65)]}
    result = build_combined_student_pdf_report(
        source, output, [_finding(1), _finding(2)], boxes_by_problem=boxes,
        file_name="sample.pdf",
    )
    assert result.markers_drawn == 2
    with fitz.open(output) as combined:
        page = combined[0]
        badges = [d["rect"] for d in page.get_drawings() if d["fill"] == (1, 1, 1)]
        assert len(badges) == 2
        assert not badges[0].intersects(badges[1])
        assert all(b.x1 < 70 and b.y0 == 50 for b in badges)


def test_combined_cache_rebuilds_pre_layout_exports_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from njit_auditor import web_app

    monkeypatch.setattr(web_app, "RUNTIME_DIR", tmp_path)
    source = tmp_path / "source.pdf"
    with fitz.open() as doc:
        doc.new_page()
        doc.save(source)
    job = web_app.JobState("example", "complete", "", "sample.pdf")
    legacy = pdf_signature(source, [[], [], job.file_name, {}, 0])
    old = tmp_path / f"student-report-{legacy}.pdf"
    old.write_bytes(source.read_bytes())
    old.with_suffix(".sha256").write_text(f"{legacy} {file_digest(old)}", encoding="ascii")
    current = web_app._prepare_combined_cache(job, source, tmp_path, [])
    assert current != old
    assert old.read_bytes() == source.read_bytes()
    timestamp = current.stat().st_mtime_ns
    assert web_app._prepare_combined_cache(job, source, tmp_path, []) == current
    assert current.stat().st_mtime_ns == timestamp
