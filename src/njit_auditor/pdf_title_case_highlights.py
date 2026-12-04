"""Locate diagnosed title words in the authored PDF text layer."""

from __future__ import annotations

import unicodedata
from collections import defaultdict
from collections.abc import Sequence

import pymupdf as fitz

from njit_auditor.models import AuditFinding
from njit_auditor.pdf_layout import _page_text_dict
from njit_auditor.pdf_models import format_bbox_detail


def _compact(text: str) -> str:
    return "".join(char for char in unicodedata.normalize("NFKC", text) if not char.isspace())


def _title_word_boxes(
    raw: dict, bounds: fitz.Rect, text: str, ranges: str
) -> list[str]:
    """Map offsets only when the entire title aligns uniquely within its rows."""
    rows = []
    for block in raw.get("blocks", []):
        for line in block.get("lines", []):
            if line.get("dir") != (1.0, 0.0) or line.get("wmode", 0):
                continue
            chars = []
            for span in line["spans"]:
                for char in span["chars"]:
                    rect = fitz.Rect(char["bbox"])
                    if (rect.tl + rect.br) / 2 in bounds:
                        # Font metric boxes can overlap the next physical line.
                        # Retain measured glyph widths and limit height to one em
                        # around the glyph baseline when the font metrics agree.
                        ascender = span["ascender"]
                        descender = span["descender"]
                        size = span["size"]
                        if ascender > 0 > descender and size > 0:
                            bottom = char["origin"][1] - size * descender / (ascender - descender)
                            rect &= fitz.Rect(rect.x0, bottom - size, rect.x1, bottom)
                        if not rect.is_empty:
                            chars.append((char, rect))
            if chars:
                rows.append((chars[0][0]["origin"], chars))
    rows.sort(key=lambda row: (round(row[0][1]), row[0][0]))
    glyph_text: list[str] = []
    glyphs: list[tuple[int, fitz.Rect]] = []
    for row_index, (_, chars) in enumerate(rows):
        for char, rect in chars:
            value = _compact(char["c"])
            glyph_text.append(value)
            glyphs.extend([(row_index, rect)] * len(value))
    authored = "".join(glyph_text)
    expected = _compact(text)
    offset = authored.find(expected)
    if not expected or offset < 0 or authored.find(expected, offset + 1) >= 0:
        return []

    boxes: list[str] = []
    for pair in ranges.split(" | "):
        start, end = map(int, pair.split(","))
        glyph_start = offset + len(_compact(text[:start]))
        glyph_end = offset + len(_compact(text[:end]))
        per_row: dict[int, fitz.Rect] = {}
        for row, rect in glyphs[glyph_start:glyph_end]:
            per_row[row] = per_row[row] | rect if row in per_row else rect
        boxes.extend(
            format_bbox_detail((rect.x0, rect.y0, rect.x1, rect.y1))
            for rect in per_row.values() if not rect.is_empty
        )
    return boxes


def attach_title_case_word_highlights(
    source: str | bytes, findings: Sequence[AuditFinding]
) -> None:
    """Measure affected pages only and leave diagnostics available if geometry is uncertain."""
    targets: dict[int, list[tuple[dict[str, str], str, str, str]]] = defaultdict(list)
    for finding in findings:
        details = finding.details
        ranges = details.pop("_title_case_ranges", "")
        text = details.pop("_title_case_text", "")
        bounds = details.pop("_title_case_bbox", "")
        if finding.page and ranges and bounds:
            targets[finding.page].append((details, text, ranges, bounds))
    if not targets:
        return

    try:
        with (fitz.open(stream=source, filetype="pdf") if isinstance(source, bytes)
              else fitz.open(source)) as pdf:
            for number, page_targets in targets.items():
                page = pdf[number - 1]
                raw = _page_text_dict(
                    page, raw=True, exclude_annotation_appearances=page.first_annot is not None
                )
                for details, text, ranges, bounds in page_targets:
                    rect = fitz.Rect(*map(float, bounds.split(",")))
                    boxes = _title_word_boxes(raw, rect, text, ranges)
                    if boxes:
                        details["highlight_bboxes"] = " | ".join(boxes)
    except (IndexError, OSError, RuntimeError, ValueError):
        # The diagnostic is still valid when the optional geometry cannot be recovered.
        return
