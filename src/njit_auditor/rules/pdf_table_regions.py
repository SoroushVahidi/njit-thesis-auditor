"""Bound table-cell ownership using borders or repeated column geometry."""

from __future__ import annotations

import re
from statistics import median

from njit_auditor.pdf_models import BBox, PdfPage, PdfReadingFrame, PdfTextLine

TABLE_RULE_EDGE_TOLERANCE_PT = 3.0
TABLE_RULE_TOP_GAP_PT = 30.0
_TABLE_NUMBER = r"(?:[a-z][.\-])?\d+(?:[.\-]\d+)*"
_TITLE_LABEL_RE = re.compile(rf"Table\s+{_TABLE_NUMBER}[.:]?", re.IGNORECASE)
_NOTE_RE = re.compile(r"^(?:notes?|source)\s*[:.]", re.IGNORECASE)
_CONTINUATION_LABEL_RE = re.compile(
    rf"Table\s+{_TABLE_NUMBER}\s+\(continued\)[.:]?", re.IGNORECASE
)


def aligned_table_rules(rules: list[BBox]) -> list[list[BBox]]:
    """Group horizontal rules with matching left and right edges."""
    groups: list[list[BBox]] = []
    for rule in sorted(rules, key=lambda item: (item.x0, item.x1, item.y0)):
        matching = next(
            (
                group for group in groups
                if abs(group[0].x0 - rule.x0) <= TABLE_RULE_EDGE_TOLERANCE_PT
                and abs(group[0].x1 - rule.x1) <= TABLE_RULE_EDGE_TOLERANCE_PT
            ),
            None,
        )
        if matching is None:
            groups.append([rule])
        else:
            matching.append(rule)
    return groups


def _table_title(line: PdfTextLine, lines: list[PdfTextLine]) -> bool:
    spans = [span for span in line.spans if span.text.strip()]
    if not spans or not spans[0].bold:
        return False
    if _CONTINUATION_LABEL_RE.fullmatch(line.text.strip()):
        return True
    if not _TITLE_LABEL_RE.fullmatch(spans[0].text.strip()):
        return False
    if len(spans) > 1:
        return True
    return any(
        0 <= other.bbox.x0 - line.bbox.x1 <= TABLE_RULE_TOP_GAP_PT
        and abs(_mid_y(line.bbox) - _mid_y(other.bbox)) <= TABLE_RULE_EDGE_TOLERANCE_PT
        and len(other.text.split()) >= 2
        for other in lines
    )


def _mid_y(box: BBox) -> float:
    return (box.y0 + box.y1) / 2


def line_in_table(line: PdfTextLine, regions: list[BBox]) -> bool:
    box = line.bbox
    tolerance = TABLE_RULE_EDGE_TOLERANCE_PT
    return any(
        region.y0 <= _mid_y(box) <= region.y1
        and region.x0 - tolerance <= box.x0
        and box.x1 <= region.x1 + tolerance
        and region.y0 - tolerance <= box.y0
        and box.y1 <= region.y1 + tolerance
        for region in regions
    )


def _has_columns(header: list[PdfTextLine]) -> bool:
    return any(
        left.bbox.x1 + TABLE_RULE_EDGE_TOLERANCE_PT < right.bbox.x0
        and abs(_mid_y(left.bbox) - _mid_y(right.bbox)) <= TABLE_RULE_EDGE_TOLERANCE_PT
        for left in header for right in header
    )


def _numbered_title_start(line: PdfTextLine) -> bool:
    spans = [span for span in line.spans if span.text.strip()]
    if not spans or not spans[0].bold:
        return False
    label = spans[0].text.strip()
    # Some PDFs place the bold word and its number in separate text runs.
    if label.casefold() == "table" and len(spans) > 1 and spans[1].bold:
        label += " " + spans[1].text.strip()
    return bool(_TITLE_LABEL_RE.fullmatch(label))


def in_one_ruled_table(page: PdfPage, targets: list[PdfTextLine]) -> bool:
    """Confirm grouped margin targets belong to one table in reading coordinates.

    Use the end of the entire title block for wrapped titles. The header's
    top rule may start after a stub column, but the separator and bottom
    must span the same columns. This is presentation evidence only.
    """
    if len(page.horizontal_rules) < 3 or not targets:
        return False
    titles = sorted(
        (b.bbox for b in page.text_blocks if b.lines and _numbered_title_start(b.lines[0])),
        key=lambda box: box.y0,
    )
    if not titles:
        return False
    lines = [line for block in page.text_blocks for line in block.lines if line.text.strip()]
    for i, title in enumerate(titles):
        limit = titles[i + 1].y0 if i + 1 < len(titles) else page.height
        rules = sorted(
            (r for r in page.horizontal_rules if title.y1 < r.y0 < limit),
            key=lambda r: r.y0,
        )
        if len(rules) < 3 or rules[0].y0 - title.y1 > TABLE_RULE_TOP_GAP_PT:
            continue
        top = rules[0]
        for group in aligned_table_rules(rules[1:]):
            if len(group) < 2:
                continue
            group.sort(key=lambda r: r.y0)
            separator, bottom = group[0], group[-1]
            if (
                abs(top.x1 - separator.x1) > TABLE_RULE_EDGE_TOLERANCE_PT
                or top.x0 < separator.x0 - TABLE_RULE_EDGE_TOLERANCE_PT
            ):
                continue
            box = BBox(x0=separator.x0, x1=separator.x1, y0=top.y0, y1=bottom.y1)
            if not all(line_in_table(line, [box]) for line in targets):
                continue
            inside = [line for line in lines if line_in_table(line, [box])]
            header = [line for line in inside if _mid_y(line.bbox) < separator.y0]
            body = [line for line in inside if _mid_y(line.bbox) > separator.y1]
            if _has_columns(header) and _has_columns(body):
                return True
    return False


def _borderless_region(title: PdfTextLine, lines: list[PdfTextLine]) -> BBox | None:
    """Require repeated, separated column starts below a recognized table title."""
    rows: list[list[PdfTextLine]] = []
    for line in lines:
        if _NOTE_RE.match(line.text.strip()):
            break
        if rows and abs(_mid_y(rows[-1][0].bbox) - _mid_y(line.bbox)) <= 3:
            rows[-1].append(line)
        else:
            rows.append([line])
    if len(rows) < 3 or rows[0][0].bbox.y0 - title.bbox.y1 > TABLE_RULE_TOP_GAP_PT:
        return None
    header = sorted(rows[0], key=lambda line: line.bbox.x0)
    if len(header) < 2 or not _has_columns(header):
        return None
    starts = [line.bbox.x0 for line in header]
    group = [*header]
    matched = 1
    font_sizes = [span.size for line in header for span in line.spans if span.size]
    pitch_limit = 2 * median(font_sizes) if font_sizes else 24.0
    previous = _mid_y(header[0].bbox)
    bottom = max(line.bbox.y1 for line in header)
    pending: list[PdfTextLine] = []
    for row in rows[1:]:
        y = _mid_y(row[0].bbox)
        if y - previous > pitch_limit:
            break
        columns = {
            index
            for line in row
            for index, x in enumerate(starts)
            if abs(line.bbox.x0 - x) <= TABLE_RULE_EDGE_TOLERANCE_PT
            and (index == len(starts) - 1 or line.bbox.x1 < starts[index + 1] - 3)
        }
        if not columns:
            break
        # A one-column run can be a wrapped cell only when bounded by
        # corroborated rows; it cannot drag following prose into the region.
        pending.extend(row)
        if len(columns) >= 2:
            group.extend(pending)
            pending.clear()
            matched += 1
            bottom = max(line.bbox.y1 for line in row)
        previous = y
    if matched < 3:
        return None
    return BBox(x0=starts[0], y0=min(line.bbox.y0 for line in header),
                x1=max(line.bbox.x1 for line in group), y1=bottom)


def table_regions(page: PdfPage) -> list[BBox]:
    """Return page-local cell boxes in the PDF's original coordinate space."""
    frame = PdfReadingFrame.for_page(page)
    if not frame.reading_rotation:
        return _table_regions_in_frame(page)
    regions = _table_regions_in_frame(frame.page_in_reading_frame(page))
    return [frame.from_reading(box) for box in regions]


def _table_regions_in_frame(page: PdfPage) -> list[BBox]:
    lines = [line for block in page.text_blocks for line in block.lines if line.text.strip()]
    titles = sorted(
        (line for line in lines if _table_title(line, lines)),
        key=lambda line: line.bbox.y0,
    )
    groups = aligned_table_rules(page.horizontal_rules)
    regions: list[BBox] = []
    for i, title in enumerate(titles):
        limit = titles[i + 1].bbox.y0 if i + 1 < len(titles) else page.height
        candidates: list[BBox] = []
        for group in groups:
            rules = [rule for rule in group if title.bbox.y1 < rule.y0 < limit]
            if len(rules) < 3 or rules[0].y0 - title.bbox.y1 > TABLE_RULE_TOP_GAP_PT:
                continue
            top, separator, bottom = rules[0], rules[1], rules[-1]
            box = BBox(x0=top.x0, y0=top.y0, x1=top.x1, y1=bottom.y1)
            inside = [line for line in lines if line_in_table(line, [box])]
            header = [line for line in inside if _mid_y(line.bbox) < separator.y0]
            if _has_columns(header) and len(inside) > len(header):
                candidates.append(box)
        if len(candidates) == 1:
            regions.append(candidates[0])
        elif not candidates:
            below = sorted(
                (line for line in lines if title.bbox.y1 <= line.bbox.y0 < limit),
                key=lambda line: (_mid_y(line.bbox), line.bbox.x0),
            )
            borderless = _borderless_region(title, below)
            if borderless is not None:
                regions.append(borderless)
    return regions
