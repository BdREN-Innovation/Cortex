"""A table as a person sees it -> rows where every value stands on its own.

A search finds one row at a time, so a row must not need the table around it.
Headings over several rows become one name per column ("Fees – Lab"), and a cell
merged over several rows or columns is repeated in each.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from bs4 import Tag

# A "heading" that reaches further down than this is a label beside the rows.
MAX_HEADING_ROWS = 4


@dataclass
class Cell:
    """One place in the grid. A merged cell is the same object everywhere it reaches."""

    text: str = ""
    heading: bool = False


def _spans_row(row: list[Cell]) -> bool:
    """One cell across the whole table: a title, or a section name between rows."""
    return len(row) > 1 and all(cell is row[0] for cell in row)


def _is_lone_title(row: list[Cell], below: list[Cell]) -> bool:
    """A title typed in the first cell, without merging it over the table."""
    filled = {id(cell) for cell in row if cell.text}
    if len(filled) != 1 or not row[0].text:
        return False
    if any(cell.heading for cell in below) and not row[0].heading:
        return True
    # The corner above the row labels is often empty.
    named = below[1:] if len(below) > 2 and not below[0].text else below
    return len(row) > 2 and len({id(cell) for cell in named if cell.text}) == len(named)


def _is_amount(text: str) -> bool:
    """A number. Not a year or a session (2025-26), which often name a column."""
    digits = "".join(str(unicodedata.digit(c)) if c.isdigit() else c for c in text)
    if re.fullmatch(r"(19|20)\d\d(\s*[-–/]\s*\d{2,4})?", digits):
        return False
    return bool(re.search(r"\d", digits)) and not re.search(r"[^\W\d_]", digits)


def _names_continue(above: list[Cell], below: list[Cell]) -> bool:
    """`below` splits a heading of `above` that is merged over several columns."""
    grouped = [
        bool(cell.text) and any(cell is other for m, other in enumerate(above) if m != n)
        for n, cell in enumerate(above)
    ]
    if not any(grouped):
        return False
    if all(grouped) and any(c.heading for c in above) and not any(c.heading for c in below):
        return False  # nothing but the markup can tell, and it says these are values
    # A heading that is merged down into this row makes it a row of headings.
    certain = any(low is high and low.text for low, high in zip(below, above))
    for group, high, low in zip(grouped, above, below):
        if group and (not low.text or (not certain and _is_amount(low.text))):
            return False
        # An empty cell is a heading's only if the labels of the rows start below
        # it. Under "Remarks" it is a remark nobody made.
        if not group and low is not high and (low.text or grouped[0] or below[0].text):
            return False
    return True


def _heading_rows(grid: list[list[Cell]]) -> int:
    marked = 0
    while marked < len(grid) and any(cell.heading for cell in grid[marked]):
        if marked and _spans_row(grid[marked]):  # a section name, not a heading
            break
        marked += 1
    # Every row marked: headings beside the rows, or used for their bold look.
    if marked == len(grid) or marked > MAX_HEADING_ROWS:
        marked = 0

    count = marked or 1
    while count < min(len(grid) - 1, MAX_HEADING_ROWS):
        above, below = grid[count - 1], grid[count]
        merged_down = marked and any(a is b and a.text for a, b in zip(above, below))
        if _spans_row(below) or not (merged_down or _names_continue(above, below)):
            break
        count += 1
    return count


def flatten(grid: list[list[Cell]]) -> tuple[list[str], list[list[str]]]:
    """(titles found above the headings, rows). The first row holds the column names."""
    grid = [row for row in grid if any(cell.text for cell in row)]

    titles = []
    while len(grid) > 2 and (_spans_row(grid[0]) or _is_lone_title(*grid[:2])):
        titles.append(grid.pop(0)[0].text)
    if not grid:
        return titles, []

    count = _heading_rows(grid)
    names = []
    for column in zip(*grid[:count]):
        # The same words twice add nothing, and a merged cell is there twice.
        names.append(" – ".join(dict.fromkeys(cell.text for cell in column if cell.text)))

    rows = [names]
    for row in grid[count:]:
        texts = [cell.text for cell in row]
        rows.append(texts[:1] + [""] * (len(row) - 1) if _spans_row(row) else texts)
    return titles, rows


def _same_width(grid: list[list[Cell]]) -> list[list[Cell]]:
    width = max((len(row) for row in grid), default=0)
    return [row + [Cell() for _ in range(width - len(row))] for row in grid]


def _span(cell: Tag, name: str) -> int:
    value = str(cell.get(name, "1")).strip()
    # Browsers stop at these too. 0 means "to the end", which is rare enough.
    return min(max(int(value), 1), 1000) if value.isascii() and value.isdigit() else 1


def html_grid(table: Tag) -> list[list[Cell]]:
    """The cells of an HTML table where a browser would put them."""
    grid: list[list[Cell]] = []
    reaching_down: dict[int, tuple[Cell, int]] = {}  # column -> cell, rows left
    group = None

    # A table inside a cell is read as part of that cell's text.
    for tr in (tr for tr in table.find_all("tr") if tr.find_parent("table") is table):
        cells = tr.find_all(["td", "th"], recursive=False)
        if tr.parent is not group:  # a merged cell ends with its thead or tbody
            group = tr.parent
            reaching_down.clear()
        # A row of headings only. One in front of each row names the row instead.
        in_head = tr.find_parent("thead") is not None or (
            bool(cells) and all(cell.name == "th" for cell in cells)
        )
        row: list[Cell] = []

        def fill() -> None:
            while len(row) in reaching_down:
                column = len(row)
                cell, left = reaching_down.pop(column)
                row.append(cell)
                if left > 1:
                    reaching_down[column] = (cell, left - 1)

        for tag in cells:
            fill()
            cell = Cell(re.sub(r"\s+", " ", tag.get_text(" ", strip=True)), in_head)
            down = _span(tag, "rowspan")
            for _ in range(_span(tag, "colspan")):
                if down > 1:
                    reaching_down[len(row)] = (cell, down - 1)
                row.append(cell)
        while reaching_down and max(reaching_down) >= len(row):
            if len(row) in reaching_down:
                fill()
            else:
                row.append(Cell())
        if row:
            grid.append(row)

    return _same_width(grid)


def _docx_text(cell: Any) -> str:
    """The words of a Word cell, with those of any table inside it."""
    parts = []
    for part in cell.iter_inner_content():
        if hasattr(part, "rows"):
            inner = {c._tc: c for row in part.rows for c in row.cells}
            parts.extend(_docx_text(c) for c in inner.values())
        else:
            parts.append(part.text)
    return " ".join(" ".join(parts).split())


def docx_grid(table: Any) -> list[list[Cell]]:
    """The cells of a python-docx table. It repeats a merged cell where it reaches."""
    seen: dict[Any, Cell] = {}
    grid = []
    for row in table.rows:
        repeats = bool(row._tr.xpath("./w:trPr/w:tblHeader"))
        cells = []
        for cell in row.cells:
            if cell._tc not in seen:
                seen[cell._tc] = Cell(_docx_text(cell), repeats)
            cells.append(seen[cell._tc])
        grid.append([Cell()] * row.grid_cols_before + cells + [Cell()] * row.grid_cols_after)
    return _same_width(grid)


def docling_grid(data: dict, clean: Callable[[str], str] = str) -> list[list[Cell]]:
    """The cells of a table in Docling's JSON. It repeats a merged cell too."""
    seen: dict[tuple[int, int], Cell] = {}
    grid = []
    for row in data["grid"]:
        cells = []
        for cell in row:
            starts = (cell["start_row_offset_idx"], cell["start_col_offset_idx"])
            if starts not in seen:
                text = " ".join(clean(cell["text"]).split())
                seen[starts] = Cell(text, bool(cell.get("column_header")))
            cells.append(seen[starts])
        grid.append(cells)
    return _same_width(grid)
