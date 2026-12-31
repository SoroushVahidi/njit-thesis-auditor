"""Synthetic PDF controls for list labels, dates, and front-matter organization."""

from __future__ import annotations

import html
from pathlib import Path

import pymupdf as fitz
import pytest
from fastapi.testclient import TestClient
from test_web_app import _inject_complete_job_with_findings

from njit_auditor.audit_runner import run_pdf_audit_full
from njit_auditor.highlight_targeting import parse_highlight_bboxes_from_details
from njit_auditor.models import AuditFinding
from njit_auditor.pdf_layout import load_pdf_layout
from njit_auditor.report_outputs import audit_findings_to_json_dict
from njit_auditor.rules.pdf_acknowledgements_indentation import (
    check_pdf_acknowledgements_organization,
)
from njit_auditor.rules.pdf_approval_page_committee_blocks import (
    check_pdf_approval_page_committee_blocks,
)
from njit_auditor.rules.pdf_citation_dates import repeated_publication_date_row

LIST_ISSUES = {"lot_repeated_table_label", "lof_repeated_figure_label"}
CITATION_ISSUES = {
    "biosketch_publication_date_repeated", "references_publication_date_repeated",
    "references_justification_differs_from_body",
}


def _write_list_controls(
    path: Path, *, repeated: bool, split: bool, header: bool,
    numbers: tuple[str, ...] = ("2.1", "2.2", "A.1"),
) -> None:
    with fitz.open() as document:
        for label in ("Table", "Figure"):
            page = document.new_page(width=612, height=792)
            page.insert_text((239, 84), f"LIST OF {label.upper()}S", fontsize=14)
            if header:
                page.insert_text((108, 115), label, fontname="tibo", fontsize=12)
                page.insert_text((509, 115), "Page", fontname="tibo", fontsize=12)
            for index, number in enumerate(numbers, 1):
                y = 128 + min(26, 600 // len(numbers)) * index
                prefix = f"{label} " if repeated else ""
                if split:
                    page.insert_text((108, y), f"{prefix}{number}", fontsize=12, fontname="tiro")
                    page.insert_text((174, y), "Review of NASA Sensors", fontsize=12)
                else:
                    page.insert_text(
                        (108, y), f"{prefix}{number} Review of NASA Sensors", fontsize=12
                    )
                page.insert_text((459, y), "..........", fontsize=12)
                page.insert_text((525, y), f"{11+index}", fontsize=12)
        body = document.new_page(width=612, height=792)
        body.insert_text((108, 85), "CHAPTER 1 INTRODUCTION", fontsize=14)
        body.insert_text((108, 151), "Table 1.1 Review of NASA Sensors", fontsize=12)
        body.insert_text((108, 242), "Figure 1.2 Review of NASA sensors.", fontsize=12)
        document.save(path)


def _list_findings(path: Path) -> list[AuditFinding]:
    return [
        finding for finding in run_pdf_audit_full(path)
        if finding.details.get("issue_type") in LIST_ISSUES
    ]


@pytest.mark.parametrize("split", [False, True])
@pytest.mark.parametrize("repeated,header", [(True, True), (False, True), (True, False)])
def test_list_labels_require_a_column_owner_and_keep_body_captions(
    tmp_path: Path, split: bool, repeated: bool, header: bool
) -> None:
    path = tmp_path / "lists.pdf"
    _write_list_controls(path, repeated=repeated, split=split, header=header)
    findings = _list_findings(path)
    if not (repeated and header):
        assert not findings
        return
    assert [finding.page for finding in findings] == [1, 2]
    assert all(finding.details["affected_entry_count"] == "3" for finding in findings)
    with fitz.open(path) as document:
        for finding, label in zip(findings, ("Table", "Figure"), strict=True):
            assert finding.page is not None
            page = document[finding.page - 1]
            targets = parse_highlight_bboxes_from_details(finding.details, rule_id="P055")
            assert len(targets) == 3
            words = page.get_text("words")
            assert [
                [word[4] for word in words if fitz.Point(
                    (word[0] + word[2]) / 2, (word[1] + word[3]) / 2
                ) in fitz.Rect(target)]
                for target in targets
            ] == [[label]] * 3


def test_dense_list_highlights_each_redundant_label(tmp_path: Path) -> None:
    path = tmp_path / "long-lists.pdf"
    numbers = tuple(f"3.{index}" for index in range(1, 44))
    _write_list_controls(path, repeated=True, split=False, header=True, numbers=numbers)
    output = audit_findings_to_json_dict(_list_findings(path), {"audit_type": "pdf"})
    with fitz.open(path) as document:
        for page_number, label in enumerate(("Table", "Figure"), 1):
            page = document[page_number - 1]
            targets = [box for f in output["findings"] if f["page"] == page_number
                       for box in parse_highlight_bboxes_from_details(f["details"], rule_id="P055")]
            assert len(targets) == len(numbers) == len(set(targets))
            for target in targets:
                marked = [w[4] for w in page.get_text("words") if
                          fitz.Point((w[0] + w[2]) / 2, (w[1] + w[3]) / 2) in fitz.Rect(target)]
                assert marked == [label]


def test_list_type_requires_a_complete_number(tmp_path: Path) -> None:
    path = tmp_path / "titles.pdf"
    _write_list_controls(
        path, header=True, repeated=True, split=False, numbers=("Design", "Layout", "Civil", "IV"),
    )
    findings = _list_findings(path)
    assert {item.details["issue_type"] for item in findings} == LIST_ISSUES
    assert all(item.details["affected_entry_count"] == "1" for item in findings)


@pytest.mark.parametrize(
    "rows,expected",
    [
        (["A. Sample. 2024. Studying Station Noise.",
          "Journal of Synthetic Examples 4, 2 (Nov. 2024)", "8–15."], 1),
        (["A. d’Example and B. (Jay) Writer. 2024. A study of “wide noise”.",
          "Journal of Synthetic Examples 4, Article abcd54 (June 2024)."], 1),
        (["A. Sample and B. Writer. 2024. A Study of Noise.",
          "Journal of Synthetic Examples 4, 2 (2024), 8–15."], 1),
        (["[1] A. Sample. 2024. A Study of Noise.",
          "Journal of Synthetic Examples 4 (June 2024)."], 1),
        (["A. Sample. 2024. A Study of Noise.",
          "Proceedings of the Sample Conference (June 2024), 8–15."], None),
        (["A. Sample. 2024. Changes in the 2024 Survey.",
          "Journal of Examples 7, Article 3.6 (Mar.", "2024), 10-15."], 2),
        (["A. Sample. 2024. Noise in Volume 4 (2024).",
          "Sample Publishing House 42–70."], None),
        (["Sample, A. (2024). A Study of Noise.",
          "Journal of Synthetic Examples 4 (2024)."], None),
        (["A. Sample. 2024. A Study of Noise.",
          "Journal of Synthetic Examples 4, 2 (2025)."], None),
        (["A. Sample. 2024. A Study of Noise.",
          "Journal of Synthetic Examples 4, accessed (April 2024)."], None),
        (["A. Sample. 2024. A Study of Noise.",
          "Journal of Synthetic Examples, Article 314159 (2024).",
          "Published online November 12, 2024."], 1),
        (["A. Sample. 2024. A Study of Noise.",
          "Journal of Synthetic Examples. (Oct. 12, 2024)."], None),
        (["A. Sample. 2024. A Study of Noise.",
          "Journal of Synthetic Examples 4, 2 (2023–2024)."], None),
        (["A. Sample. 2024. NASA Noise in 2024.",
          "Journal of Examples 4. https://example.org/2024 doi:10.9999/example.2024"], None),
    ],
)
def test_citation_year_evidence(rows: list[str], expected: int | None) -> None:
    assert repeated_publication_date_row(rows) == expected


def _write_citation_controls(
    path: Path, *, duplicate: bool, ragged: bool, numbered: bool, justified_body: bool = True
) -> None:
    with fitz.open() as document:
        sketch = document.new_page(width=612, height=792)
        sketch.insert_text((215, 85), "BIOGRAPHICAL SKETCH", fontsize=14)
        sketch.insert_text((108, 190), "Presentations and Publications:", fontsize=12)
        for n in range(3):
            sketch.insert_text((108, 230 + n * 44), "A. Sample. 2024. Studying Noise.", fontsize=12)
            date = " (2024)" if duplicate else ""
            sketch.insert_text(
                (144, 244 + n * 44), f"Journal of Test Examples 4, 2{date}, 8–15.", fontsize=12
            )
        body = document.new_page(width=612, height=792)
        body.insert_text((108, 92), "CHAPTER 1 INTRODUCTION", fontsize=14)
        paragraph = (
            "A local instrument records repeated measurements in a controlled work space. "
            "Each independently measured value is compared against a station reference. "
            "The trial runs on a preset schedule and the result is recorded with care. "
        ) * 2
        for n in range(4):
            y = 129 + n * 128
            assert body.insert_textbox(
                (108, y, 540, y + 111), paragraph, fontsize=12, fontname="tiro",
                align=fitz.TEXT_ALIGN_JUSTIFY if justified_body else fitz.TEXT_ALIGN_LEFT,
            ) >= 0
        refs = document.new_page(width=612, height=792)
        refs.insert_text((267, 85), "REFERENCES", fontsize=14)
        for n in range(6):
            y = 125 + n * 84
            if numbered:
                refs.insert_text((108, y), f"[{n+1}]", fontsize=12)
            x = 141 if numbered else 108
            first = "A. Sample. 2024. A Study of Noise Across Independent Test Stations."
            continuation = "Journal of Synthetic Examples and Portable Measurement Settings 4, 2"
            date = " (2024)," if duplicate else ","
            edge = 540 - (0, 29, 15, 31, 24, 20)[n] if ragged else 540
            for left, baseline, content in ((x, y, first), (141, y + 14, continuation + date)):
                horizontal_scale = (edge - left) / fitz.get_text_length(content, fontsize=12)
                origin = fitz.Point(left, baseline)
                refs.insert_text(
                    origin, content, fontsize=12,
                    morph=(origin, fitz.Matrix(horizontal_scale, 1)),
                )
            refs.insert_text((141, y + 28), "8–15. https://example.org/2024", fontsize=12)
        document.save(path)


@pytest.mark.parametrize("numbered", [True, False])
@pytest.mark.parametrize(
    "duplicate,ragged,justified_body",
    [(True, True, True), (False, False, True), (False, True, False)],
)
def test_citation_controls_preserve_styles_and_last_lines(
    tmp_path: Path, numbered: bool, duplicate: bool, ragged: bool, justified_body: bool
) -> None:
    path = tmp_path / "references.pdf"
    _write_citation_controls(
        path, duplicate=duplicate, ragged=ragged, numbered=numbered, justified_body=justified_body,
    )
    findings = [
        finding for finding in run_pdf_audit_full(path)
        if finding.details.get("issue_type") in CITATION_ISSUES
    ]
    expected = set(CITATION_ISSUES) if duplicate else set()
    assert {f.details["issue_type"] for f in findings} == expected
    for finding in findings:
        assert finding.details["bbox"]
        assert finding.details["suggested_fix"]
        assert "Sample" not in str(finding)
    raw = audit_findings_to_json_dict(findings, {"audit_type": "pdf"})
    assert all(item["student_visible_problem"] for item in raw["findings"])


@pytest.mark.parametrize(
    "paragraphs,expected",
    [
        (("I thank my advisor for the thoughtful feedback.",
          "I thank the committee members for reviewing the work.",
          "I thank my family for their encouragement."), None),
        (("I thank my advisor for the thoughtful feedback.",
          "I thank the committee members for reviewing the work.",
          "I thank my family for their encouragement.",
          "I thank the laboratory for technical support."), "acknowledgements_group_order"),
        (("I start by acknowledging my advisors for technical support.",
          "I thank my committee for their careful review."), None),
        (("I thank my advisor for guidance. I joined my committee at the workshop.",
          "I thank my committee for their careful review."), None),
        (("I thank my advisor, who taught the course, and my committee.",
          "I thank my family for encouragement."), "acknowledgements_group_order_review"),
        (("I thank my advisor who chaired my committee.",
          "I thank my committee for reviewing the manuscript."), None),
        (("I thank my advisor because my committee suggested the project.",
          "I thank my committee for their careful review."), None),
        (("I thank my advisor for the thoughtful feedback.",
          "I thank my committee for their careful review.",
          "I thank the laboratory for technical support.",
          "I appreciate the foundation for financial support."), None),
        (("I thank my advisor for guidance.",
          "I thank my committee for careful review.",
          "I acknowledge the school for providing funding as a research advisor."), None),
        (("My family lived close to campus throughout these years.",
          "I thank my advisor for guidance during this project.",
          "I thank my committee for their thoughtful questions."), None),
        (("I appreciate the thoughtful guidance throughout this project.",
          "I thank the committee members for reviewing the work.",
          "I thank my family for their encouragement."), None),
        (("I thank my advisor and the committee members for reviewing the work.",
          "I appreciate numerous colleagues for encouraging me."),
         "acknowledgements_group_order_review"),
    ],
)
def test_acknowledgments_order_and_ambiguity(
    tmp_path: Path, paragraphs: tuple[str, ...], expected: str | None
) -> None:
    path = tmp_path / "acknowledgments.pdf"
    with fitz.open() as document:
        page = document.new_page(width=612, height=792)
        page.insert_text((233, 85), "ACKNOWLEDGMENTS", fontsize=14)
        for index, text in enumerate(paragraphs):
            page.insert_text((144 if index else 108, 132 + 25 * index), text, fontsize=12)
        document.save(path)
    findings = check_pdf_acknowledgements_organization(load_pdf_layout(str(path)))
    assert [f.details["issue_type"] for f in findings] == ([expected] if expected else [])
    if expected and expected.endswith("_review"):
        assert findings[0].details["triage_tier"] == "review"
        assert findings[0].message.startswith("Human review")


@pytest.mark.parametrize("outside_first", [False, True])
@pytest.mark.parametrize("blank", [False, True])
@pytest.mark.parametrize("advisor_first", [False, True])
def test_committee_checks_explicit_labels_only(
    tmp_path: Path, outside_first: bool, blank: bool, advisor_first: bool
) -> None:
    path = tmp_path / "approval.pdf"
    outside = ("External committee member", "Affiliation:" if blank else "Affiliation: Example Lab")
    internal = ("Committee member", "Affiliation: NJIT")
    with fitz.open() as document:
        page = document.new_page(width=612, height=792)
        page.insert_text((238, 85), "APPROVAL PAGE", fontsize=14)
        roles = (outside, internal) if outside_first else (internal, outside)
        advisor = ("Dissertation Advisor", "NJIT")
        roles = (advisor, *roles) if advisor_first else (*roles, advisor)
        for index, (role, affiliation) in enumerate(roles):
            y = 135 + index * 58
            page.insert_text((108, y), role, fontsize=12)
            page.insert_text((108, y + 15), affiliation, fontsize=12)
        document.save(path)
    expected = set()
    if not advisor_first:
        expected.add("approval_page_advisor_after_committee_member")
    if outside_first:
        expected.add("approval_page_njit_affiliation_after_external_member")
    if blank:
        expected.add("approval_page_external_member_affiliation_field_blank")
    findings = check_pdf_approval_page_committee_blocks(load_pdf_layout(str(path)))
    assert {f.details["issue_type"] for f in findings} == expected


@pytest.mark.parametrize("point,size", [((108, 235), 11), ((260, 220), 11),
                                        ((260, 219), 11), ((260, 220), 12)])
def test_explicit_affiliation_can_have_a_separate_value(
    tmp_path: Path, point: tuple[int, int], size: int
) -> None:
    path = tmp_path / "approval-fields.pdf"
    with fitz.open() as document:
        page = document.new_page(width=612, height=792)
        page.insert_text((238, 85), "APPROVAL PAGE", fontsize=14)
        page.insert_text((108, 135), "Dissertation Advisor")
        page.insert_text((108, 150), "Affiliation: NJIT")
        page.insert_text((108, 205), "External committee member")
        page.insert_text((108, 220), "Affiliation:")
        page.insert_text(point, "Example Research Institute", fontsize=size)
        document.save(path)
    findings = check_pdf_approval_page_committee_blocks(load_pdf_layout(str(path)))
    assert not findings


def test_web_pdf_and_desktop_export_share_actionable_advice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from njit_auditor import web_app
    from njit_auditor.desktop_exports import render_export
    from njit_auditor.desktop_protocol import encode

    runtime = tmp_path / "web_audits"
    monkeypatch.setenv("NJIT_AUDITOR_WEB_RUNTIME_DIR", str(runtime))
    monkeypatch.setattr(web_app, "RUNTIME_DIR", runtime)
    monkeypatch.setattr(web_app, "_jobs", {})
    path = tmp_path / "lists.pdf"
    _write_list_controls(path, repeated=True, split=True, header=True)
    findings = _list_findings(path)
    job_id = _inject_complete_job_with_findings(
        web_app, tmp_path, findings=findings, file_name=path.name, audit_type="pdf", page_count=3
    )
    (runtime / job_id / "upload.pdf").write_bytes(path.read_bytes())
    job = web_app._get_job(job_id)
    assert job is not None
    client = TestClient(web_app.app)
    response = client.get(f"/audits/{job_id}")
    assert response.status_code == 200
    assert "Keep the 'Table' heading and entry numbers" in html.unescape(response.text)
    web_pdf = client.get(f"/audits/{job_id}/download/comments.pdf")
    assert web_pdf.status_code == 200
    desktop = runtime / job_id / "desktop"
    desktop.mkdir()
    render_export(desktop, job, {
        "kind": "comments", "params": {}, "raw_findings": encode(
            audit_findings_to_json_dict(findings, {"audit_type": "pdf"})["findings"]
        ),
    })
    with (
        fitz.open(stream=web_pdf.content, filetype="pdf") as hosted,
        fitz.open(next(desktop.glob("*.pdf"))) as offline,
    ):
        hosted_text = " ".join(" ".join(page.get_text().split()) for page in hosted)
        assert "Keep the 'Table' heading and entry numbers" in hosted_text
        assert [page.get_text() for page in hosted] == [page.get_text() for page in offline]


@pytest.mark.parametrize("heading", ["BIBLIOGRAPHY", "REFERENCES"])
def test_references_name_in_contents_and_section(heading: str) -> None:
    with fitz.open() as document:
        contents = document.new_page()
        contents.insert_text((210, 85), "TABLE OF CONTENTS")
        for y, label, folio in [(120, "Chapter", "Page"), (152, "1 INTRODUCTION", "1"),
                                (182, heading, "7")]:
            contents.insert_text((108, y), label)
            contents.insert_text((512, y), folio)
        for index in range(6):
            page = document.new_page()
            page.insert_text((108, 90), "CHAPTER 1 INTRODUCTION" if not index else "Measurements")
        document.new_page().insert_text((220, 82), heading)
        errors: list[str] = []
        findings = run_pdf_audit_full(document.tobytes(), check_failures=errors)
    assert not errors
    names = {(f.page, f.details.get("issue_type")) for f in findings
             if "bibliography" in f.details.get("issue_type", "")}
    assert names == ({
        (1, "toc_references_named_bibliography"), (8, "references_heading_named_bibliography"),
    } if heading == "BIBLIOGRAPHY" else set())


def test_spacing_explanation_uses_the_required_pitch() -> None:
    from njit_auditor.finding_explanations import _p036_spacing_explanation

    details = {"gap_points": "14.0", "required_gap_points": "28.0", "gap_ratio": "1.00"}
    assert "0.50x the expected spacing" in _p036_spacing_explanation(details, page=2)

@pytest.mark.parametrize(
    "institution,continuation,expected",
    [
        ("Example University", "", True),
        ("Example University, Newark, NJ", "", False),
        ("Example University", "Newark, NJ", False),
        ("New Jersey Institute of Technology", "", False),
    ],
)
def test_committee_university_location_review(
    tmp_path: Path, institution: str, continuation: str, expected: bool,
) -> None:
    path = tmp_path / "committee.pdf"
    with fitz.open() as document:
        page = document.new_page(width=612, height=792)
        for y, text in [
            (85, "APPROVAL PAGE"), (135, "Dissertation Advisor"),
            (150, "Professor, NJIT"), (210, "Committee Member"),
            (225, f"Assistant Professor of Engineering, {institution}"), (240, continuation),
        ]:
            if text:
                page.insert_text((108, y), text, fontsize=12)
        document.save(path)
    findings = check_pdf_approval_page_committee_blocks(load_pdf_layout(str(path)))
    issue = "approval_page_university_location_review"
    reviews = [f for f in findings if f.details["issue_type"] == issue]
    assert len(reviews) == int(expected)
    if expected:
        assert reviews[0].details["triage_tier"] == "review"
        assert "city and state" in reviews[0].details["suggested_fix"]


@pytest.mark.parametrize(
    ("earlier", "later", "institution", "expected"),
    [
        ("Associate Professor", "Professor", "NJIT", True),
        ("Assistant Professor", "Associate Professor", "NJIT", True),
        ("Professor", "Associate Professor", "NJIT", False),
        ("Assistant Professor", "Assistant Professor", "NJIT", False),
        ("Visiting Professor", "Professor", "NJIT", False),
        ("Associate Professor", "Professor", "Example College", False),
        ("Associate Professor", "Professor Emeritus", "NJIT", False),
    ],
)
def test_committee_rank_order_requires_two_explicit_internal_faculty_rows(
    tmp_path: Path, earlier: str, later: str, institution: str, expected: bool,
) -> None:
    path = tmp_path / "ranks.pdf"
    with fitz.open() as pdf:
        page = pdf.new_page(width=612, height=792)
        for y, text in [
            (85, "APPROVAL PAGE"),
            (135, "Dissertation Advisor"),
            (150, "Assistant Professor, NJIT"),
            (210, "Committee Member"),
            (225, f"{earlier}, Department of Examples, NJIT"),
            (285, "Committee Member"),
            (300, f"{later}, Department of Examples, {institution}"),
        ]:
            page.insert_text((108, y), text, fontsize=12)
        pdf.save(path)
    findings = check_pdf_approval_page_committee_blocks(load_pdf_layout(str(path)))
    reviews = [f for f in findings if f.details["issue_type"] == "approval_page_rank_order_review"]
    assert len(reviews) == int(expected)
    if expected:
        assert reviews[0].rule_id == "P068"
        assert reviews[0].details["triage_tier"] == "review"
        assert len(reviews[0].details["highlight_bboxes"].split(" | ")) == 2
        assert "rank" in reviews[0].details["suggested_fix"]


def test_rank_review_uses_visible_word_separators_in_pdf_runs(tmp_path: Path) -> None:
    path = tmp_path / "separators.pdf"
    with fitz.open() as pdf:
        page = pdf.new_page(width=612, height=792)
        for y, text in [
            (85, "APPROVAL PAGE"), (135, "Dissertation Advisor"),
            (150, "Assistant Professor, NJIT"), (210, "Committee Member"),
            (225, "Associate Professor, NJIT"), (285, "Committee Member"),
            (300, "Professor, NJIT"),
        ]:
            page.insert_text((108, y), text, fontsize=12)
        pdf.save(path)
    model = load_pdf_layout(str(path))
    for block in model.pages[0].text_blocks:
        for line in block.lines:
            if line.bbox.y0 > 100:
                line.text_with_separators = line.text
                line.text = line.text.replace(" ", "")
    (review,) = check_pdf_approval_page_committee_blocks(model)
    assert review.details["issue_type"] == "approval_page_rank_order_review"


@pytest.mark.parametrize(
    ("earlier", "later", "expected"),
    [
        ("Assistant Professor of Design, Example University",
         "Assistant Professor of Design, NJIT", True),
        ("Associate Professor of Design, Sample College, Test City, NJ",
         "Executive Director, Center for Design, NJIT", True),
        ("Professor, Example College, Sampleton, NJ",
         "Executive Director, Design and Education, NJIT", True),
        ("Professor, Department of Design, Example University",
         "Professor, New Jersey Institute of Technology", True),
        ("Professor, NJIT", "Professor, Example University", False),
        ("Professor, Example University", "Professor, Sample University", False),
        ("Professor, NJIT", "Professor, NJIT", False),
        ("Professor, NJIT and Example University", "Professor, NJIT", False),
        ("Professor, Example University, NJIT", "Professor, NJIT", False),
        ("Professor, Example University", "Professor, Example University, NJIT", False),
        ("Professor, Example University", "Director, Sample College, NJIT", False),
        ("Professor, Example University", "Professor, Non-NJIT", False),
        ("Professor, Example Research", "Professor, NJIT", False),
        ("Professor, Example University", "Research Fellow, Unknown", False),
    ],
)
def test_committee_printed_affiliation_order(earlier: str, later: str, expected: bool) -> None:
    from njit_auditor.polished_comments import (
        build_polished_comment,
        resolve_suggested_fix_for_display,
    )

    with fitz.open() as pdf:
        page = pdf.new_page()
        for i, text in enumerate([
            "APPROVAL PAGE", "Thesis Advisor", "Professor, NJIT",
            "Committee Member", earlier, "Committee Member", later,
        ]):
            page.insert_text((108, 85 + 27 * i), text)
        model = load_pdf_layout(pdf.tobytes())
    findings = check_pdf_approval_page_committee_blocks(model)
    issue = "approval_page_affiliation_order_review"
    reviews = [f for f in findings if f.details["issue_type"] == issue]
    assert len(reviews) == int(expected)
    if expected:
        (review,) = reviews
        assert review.rule_id == "P068" and review.details["triage_tier"] == "review"
        boxes = parse_highlight_bboxes_from_details(review.details)
        assert len(boxes) == 2
        assert boxes[0][1] < 193 < boxes[0][3] and boxes[1][1] < 247 < boxes[1][3]
        assert review.details["bbox"] == review.details["highlight_bboxes"].split(" | ")[1]
        advice = review.details["suggested_fix"]
        assert resolve_suggested_fix_for_display("P068", issue, existing=advice) == advice
        assert "NJIT" in advice and "roster" in advice
        comment = build_polished_comment(rule_id="P068", issue_type=issue, page=1)
        assert "affiliation" in comment and "NJIT" in comment
        assert "Example" not in str(review) and "Sample" not in str(review)
        report = audit_findings_to_json_dict([review], {"audit_type": "pdf"})
        assert report["findings"][0]["student_visible_problem"]


@pytest.mark.parametrize("middle", [
    ["Thesis Co-Advisor", "Professor, NJIT"],
    ["Committee Member", "Professor, Unknown"],
    ["Second affiliation, NJIT"],
    ["Committee Member", "Professor, Example University", "Second affiliation, NJIT"],
])
def test_committee_affiliation_order_respects_block_boundaries(middle: list[str]) -> None:
    with fitz.open() as pdf:
        page = pdf.new_page()
        for i, text in enumerate([
            "APPROVAL PAGE", "Thesis Advisor", "Professor, Example University",
            "Committee Member", "Professor, Example University", *middle,
            "Committee Member", "Professor, NJIT",
        ]):
            page.insert_text((108, 85 + 27 * i), text)
        model = load_pdf_layout(pdf.tobytes())
    findings = check_pdf_approval_page_committee_blocks(model)
    issues = {f.details["issue_type"] for f in findings}
    assert "approval_page_affiliation_order_review" not in issues
    assert "approval_page_university_location_review" in issues


def test_committee_printed_order_preserves_distinct_rank_and_location_reviews() -> None:
    with fitz.open() as pdf:
        page = pdf.new_page()
        for i, text in enumerate([
            "APPROVAL PAGE", "Thesis Advisor", "Professor, NJIT",
            "Committee Member", "Professor, Example University",
            "Committee Member", "Associate Professor, NJIT",
            "Committee Member", "Professor, NJIT",
        ]):
            page.insert_text((108, 85 + 27 * i), text)
        model = load_pdf_layout(pdf.tobytes())
    findings = check_pdf_approval_page_committee_blocks(model)
    expected = {
        "approval_page_university_location_review": [193],
        "approval_page_affiliation_order_review": [193, 247],
        "approval_page_rank_order_review": [247, 301],
    }
    assert len(findings) == len(expected)
    for finding in findings:
        baselines = expected.pop(finding.details["issue_type"])
        boxes = parse_highlight_bboxes_from_details(finding.details)
        for box, y in zip(boxes, baselines, strict=True):
            assert box[1] < y < box[3]
    assert not expected
