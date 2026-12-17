"""Small helpers for preserving data in pipe-style Markdown tables."""
import re


def pipe_cells(line: str) -> list[str]:
    text = line.strip()
    if text.startswith('|'):
        text = text[1:]
    cells = []
    current_cell = ""
    escaped = False

    for char in text:
        if escaped:
            if char == "|":
                current_cell += "|"
            else:
                current_cell += "\\" + char
            escaped = False
        elif char == "\\":
            escaped = True
        elif char == "|":
            cells.append(current_cell.strip())
            current_cell = ""
        else:
            current_cell += char

    if escaped:
        current_cell += "\\"
    # A closing border has already saved the final cell, including an empty one.
    if current_cell or not cells:
        cells.append(current_cell.strip())
    return cells


def is_header_separator(cells: list[str], header: list[str]) -> bool:
    return len(cells) == len(header) and all(re.fullmatch(r':?-+:?', cell) for cell in cells)
