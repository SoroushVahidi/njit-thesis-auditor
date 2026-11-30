"""Synthetic PDF regressions for the named front-matter heading weight check."""

from __future__ import annotations

from typing import Any

import pymupdf as fitz
import pytest

from njit_auditor import pdf_layout
from njit_auditor.rules.pdf_headings import check_named_frontmatter_headings


def _heading_pdf(runs: list[tuple[str, str]], *, subset: bool = False) -> bytes:
    """Draw isolated centered heading runs with actual PDF font resources."""
    size = 14
    fonts = {
        name: fitz.Font(fontbuffer=fitz.Font("tibo").buffer.replace(b"Bold", b"Firm"))
        if name == "neutral" else fitz.Font(name)
        for _, name in runs
    }
    widths = [fonts[name].text_length(text, fontsize=size) for text, name in runs]
    with fitz.open() as doc:
        page = doc.new_page(width=612, height=792)
        if "neutral" in fonts:
            page.insert_font(fontname="neutral", fontbuffer=fonts["neutral"].buffer)
        x = (page.rect.width - sum(widths)) / 2
        for (text, name), width in zip(runs, widths, strict=True):
            page.insert_text((x, 90), text, fontname=name, fontsize=size)
            x += width
        if subset:
            doc.subset_fonts()
        return doc.tobytes()


@pytest.mark.parametrize("subset", [False, True], ids=["embedded", "embedded-subset"])
def test_unfamiliar_bold_face_uses_extracted_span_flag(subset: bool) -> None:
    pdf = _heading_pdf([("ABSTRACT", "neutral")], subset=subset)
    with fitz.open(stream=pdf, filetype="pdf") as doc:
        base_font = doc[0].get_fonts()[0][3]
        assert ("+" in base_font) is subset
    layout = pdf_layout.load_pdf_layout(pdf)
    span = layout.pages[0].text_blocks[0].lines[0].spans[0]
    assert span.extracted_bold and not span.bold
    assert not check_named_frontmatter_headings(layout)


@pytest.mark.parametrize(
    ("fonts", "expected_warning"),
    [(("tibo", "tibo"), False), (("tiro", "tiro"), True),
     (("neutral", "tiro"), True), (("tiro", "tibo"), True)],
    ids=["bold", "regular", "mixed-unfamiliar", "mixed-conventional"],
)
def test_all_visible_heading_letters_need_bold(
    fonts: tuple[str, str], expected_warning: bool,
) -> None:
    pdf = _heading_pdf([("LIST OF ", fonts[0]), ("FIGURES", fonts[1])])
    findings = check_named_frontmatter_headings(pdf_layout.load_pdf_layout(pdf))
    assert bool(findings) is expected_warning
    if expected_warning:
        assert len(findings) == 1
        assert findings[0].details["bold"] == "False"
        assert findings[0].details["centered"] == "True"


@pytest.mark.parametrize(
    ("name", "flags", "expected_warning"),
    [("ABCDEF+CMBX12", None, False), ("Calibri-Bold", 0, False),
     (None, fitz.TEXT_FONT_BOLD, False), (None, None, True),
     ("Anonymous", -1, True), ("Anonymous", "16", True)],
    ids=["latex-fallback", "word-name-fallback", "missing-name", "no-evidence",
         "invalid-negative", "invalid-type"],
)
def test_missing_or_inconclusive_font_evidence(
    monkeypatch: pytest.MonkeyPatch, name: str | None, flags: object, expected_warning: bool,
) -> None:
    pdf = _heading_pdf([("ABSTRACT", "tiro")])
    original = pdf_layout._page_text_dict

    def extracted(page: fitz.Page, **options: Any) -> dict[str, Any]:
        data = original(page, **options)
        span = data["blocks"][0]["lines"][0]["spans"][0]
        span["font"] = name
        if flags is None:
            span.pop("flags", None)
        else:
            span["flags"] = flags
        return data

    monkeypatch.setattr(pdf_layout, "_page_text_dict", extracted)
    layout = pdf_layout.load_pdf_layout(pdf)
    assert bool(check_named_frontmatter_headings(layout)) is expected_warning
