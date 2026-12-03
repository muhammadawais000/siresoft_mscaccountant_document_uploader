"""Tesseract TSV to words with positions (``extraction/ocr_layout.py``)."""

import pytest

from document_intake.extraction import ocr_layout

HEADER = "\t".join(
    [
        "level",
        "page_num",
        "block_num",
        "par_num",
        "line_num",
        "word_num",
        "left",
        "top",
        "width",
        "height",
        "conf",
        "text",
    ]
)


def row(text: str, left: int, top: int, conf: float = 90, width: int = 100) -> str:
    return f"5\t1\t1\t1\t1\t1\t{left}\t{top}\t{width}\t30\t{conf}\t{text}"


def read(*rows: str, dpi: float = 300) -> list[dict]:
    return ocr_layout.words_from_tsv("\n".join([HEADER, *rows]), dpi)


def test_pixels_become_points() -> None:
    (word,) = read(row("Balance", 300, 600, width=150))
    assert (word["x0"], word["x1"], word["top"], word["bottom"]) == (72, 108, 144, 151.2)


def test_words_of_one_line_share_a_top() -> None:
    words = read(
        row("Mar", 100, 600), row("3", 220, 604), row("Fee", 400, 598), row("Next", 100, 660)
    )
    tops = {w["text"]: w["top"] for w in words}
    assert tops["Mar"] == tops["3"] == tops["Fee"]
    assert tops["Next"] > tops["Mar"]
    assert [w["text"] for w in words] == ["Mar", "3", "Fee", "Next"]  # then left to right


@pytest.mark.parametrize(
    ("printed", "read_as"),
    [
        ("70,00", "70.00"),
        ("1,234,56-", "1,234.56-"),
        ("(12,50)", "(12.50)"),
        ("1,234", "1,234"),  # thousands, not cents
        ("1,234.56", "1,234.56"),
        ("Mar,03", "Mar,03"),
    ],
)
def test_comma_for_the_decimal_point(printed: str, read_as: str) -> None:
    (word,) = read(row(printed, 100, 100))
    assert word["text"] == read_as


def test_empty_and_unrecognised_boxes_are_left_out() -> None:
    words = read(
        row("", 100, 100), row("noise", 100, 200, conf=-1), "garbage line", row("Ok", 1, 1)
    )
    assert [w["text"] for w in words] == ["Ok"]


def test_page_text_keeps_lines() -> None:
    words = read(row("Opening", 100, 100), row("balance", 260, 102), row("500.00", 900, 160))
    assert ocr_layout.page_text(words) == "Opening balance\n500.00"
