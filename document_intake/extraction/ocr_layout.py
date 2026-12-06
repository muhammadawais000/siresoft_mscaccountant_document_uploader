"""Words and their positions from OCR (Tesseract or PaddleOCR), for the column reader.

A scanned statement has no text layer, so ``bank_layout`` cannot use pdfplumber's
characters. Tesseract gives every word with its box; this module turns them into the same
shape (``text``, ``x0``, ``x1``, ``top``, ``bottom`` in points), so a scan's rows are placed
under the column headings by the same code as a digital PDF's. The balance checks after it
catch what OCR misreads: such pages go to the vision model or to the reviewer.

Pure Python, no Django. Never put statement content in log records.
"""

from __future__ import annotations

import csv
import io
import re
from collections.abc import Iterable, Sequence
from typing import Any

# An amount OCR read with a comma for the decimal point ("70,00", "1,234,56-"): the dot is
# small on a scan. Only exactly two digits after the last comma, so "1,234" stays as it is.
_DECIMAL_COMMA = re.compile(r"^(\(?-?\$?(?:\d{1,3}(?:,\d{3})*|\d+)),(\d{2}\)?-?)$")
LINE_SHARE = 0.6  # words whose middles are closer than this share of a word's height: one line


def words_from_tsv(tsv: str, dpi: float) -> list[dict[str, Any]]:
    """Every recognised word of one page, in points, top to bottom. Words of one visual
    line share one ``top``, so the column reader keeps them on one line although a scan's
    words rarely line up to the pixel."""
    scale = 72 / dpi
    found: list[dict[str, Any]] = []
    for row in csv.DictReader(io.StringIO(tsv), delimiter="\t", quoting=csv.QUOTE_NONE):
        text = (row.get("text") or "").strip()
        try:
            confident = float(row.get("conf") or -1) >= 0
            left, top, width, height = (int(row[key]) for key in ("left", "top", "width", "height"))
        except (TypeError, ValueError):
            continue
        if not text or not confident:
            continue
        found.append(
            {
                "text": _DECIMAL_COMMA.sub(r"\1.\2", text),
                "x0": left * scale,
                "x1": (left + width) * scale,
                "top": top * scale,
                "bottom": (top + height) * scale,
            }
        )
    return _one_top_per_line(found)


def words_from_lines(
    lines: Iterable[tuple[str, float, Sequence[float]]], dpi: float, min_score: float = 0.0
) -> list[dict[str, Any]]:
    """Words of one page from PaddleOCR's text lines: (text, score 0..1, box in pixels as
    x0, y0, x1, y1). PaddleOCR gives a box per line or phrase, not per word, so each word
    gets its share of the box by its place in the text (a statement's columns are far
    apart: PaddleOCR gives them boxes of their own). Same shape as ``words_from_tsv``."""
    scale = 72 / dpi
    found: list[dict[str, Any]] = []
    for text, score, box in lines:
        text = (text or "").strip()
        if not text or score < min_score or len(box) != 4:
            continue
        left, top, right, bottom = (float(value) for value in box)
        width = (right - left) / len(text)
        for match in re.finditer(r"\S+", text):
            found.append(
                {
                    "text": _DECIMAL_COMMA.sub(r"\1.\2", match.group()),
                    "x0": (left + match.start() * width) * scale,
                    "x1": (left + match.end() * width) * scale,
                    "top": top * scale,
                    "bottom": bottom * scale,
                }
            )
    return _one_top_per_line(found)


def _one_top_per_line(words: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if not words:
        return words
    words.sort(key=_middle)
    heights = sorted(word["bottom"] - word["top"] for word in words)
    tolerance = heights[len(heights) // 2] * LINE_SHARE
    middle = top = None
    for word in words:
        if middle is None or _middle(word) - middle > tolerance:
            middle, top = _middle(word), word["top"]
        word["top"] = top
    return sorted(words, key=lambda word: (word["top"], word["x0"]))


def _middle(word: dict[str, Any]) -> float:
    return float(word["top"] + word["bottom"]) / 2


def page_text(words: list[dict[str, Any]]) -> str:
    """The page as lines of text (for the summary labels: opening balance, period...)."""
    lines: list[list[dict[str, Any]]] = []
    for word in words:
        if not lines or word["top"] != lines[-1][0]["top"]:
            lines.append([])
        lines[-1].append(word)
    return "\n".join(" ".join(word["text"] for word in line) for line in lines)
