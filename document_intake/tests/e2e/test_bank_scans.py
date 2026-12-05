"""Scanned bank statements read by code from Tesseract's words, before the vision model.
Tesseract itself is replaced by its TSV output, built here. Names and amounts are invented."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

import pytest

from document_intake.exceptions import ExtractionError
from document_intake.extraction import bank_layout, ocr_layout, sources
from document_intake.tests.e2e.test_bank_statement import BankPages, codes, lines, run
from document_intake.tests.unit.test_sources import scanned_pdf

pytestmark = pytest.mark.django_db

DPI = 300
# Left edges of the text columns, right edges of the amount columns (points).
DATE_X, DESCRIPTION_X, DEBIT_X, CREDIT_X, BALANCE_X = 40, 90, 330, 420, 540
CHAR = 5.0  # points per character
TSV_HEADER = "\t".join(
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


def _px(points: float) -> int:
    return round(points * DPI / 72)


def tsv(lines_of_words: list[list[tuple[str, float]]], wobble: float = 0.0) -> str:
    """Tesseract's TSV for lines of (word, left edge in points); every other word sits
    ``wobble`` points lower, as on a slightly uneven scan."""
    out = [TSV_HEADER]
    for number, words in enumerate(lines_of_words):
        top = 100 + 14 * number
        for index, (text, x) in enumerate(words):
            shift = wobble if index % 2 else 0.0
            box = (_px(x), _px(top + shift), _px(len(text) * CHAR), _px(8))
            out.append("\t".join(str(v) for v in (5, 1, 1, 1, 1, index + 1, *box, 91, text)))
        out.append("\t".join(["4", "1", "1", "1", "1", "0", "0", "0", "0", "0", "-1", ""]))
    return "\n".join(out)


def _words(text: str, x: float) -> list[tuple[str, float]]:
    found, cursor = [], x
    for word in text.split():
        found.append((word, cursor))
        cursor += (len(word) + 1) * CHAR
    return found


def _right(text: str, right: float) -> list[tuple[str, float]]:
    return [(text, right - len(text) * CHAR)] if text else []


def scan_page(
    rows: list[tuple[str, str, str, str, str]], header: list[str], balance: str = "Balance"
) -> str:
    printed = [_words(line, DATE_X) for line in header]
    printed.append(
        [
            ("Date", DATE_X),
            ("Description", DESCRIPTION_X),
            *_right("Withdrawals", DEBIT_X),
            *_right("Deposits", CREDIT_X),
            *_right(balance, BALANCE_X),
        ]
    )
    for date, description, debit, credit, balance in rows:
        printed.append(
            _words(date, DATE_X)
            + _words(description, DESCRIPTION_X)
            + _right(debit, DEBIT_X)
            + _right(credit, CREDIT_X)
            + _right(balance, BALANCE_X)
        )
    return tsv(printed, wobble=0.8)


HEADER = ["Lakeshore Savings Bank", "Statement period March 1 to March 31, 2026"]
PAGE_1 = [
    ("Mar 1", "Opening balance", "", "", "500.00"),
    ("Mar 3", "Payroll deposit", "", "1,200.00", "1,700.00"),
    ("Mar 5", "Rent payment", "1,000.00", "", "700.00"),
]
PAGE_2 = [
    ("Mar 9", "Customer transfer", "", "450,00", "1,150.00"),  # OCR: comma for the dot
    ("Mar 31", "Monthly fee", "12.50", "", "1,137.50"),
]


@pytest.fixture(autouse=True)
def _scans(settings, monkeypatch) -> None:
    settings.DOCUMENT_INTAKE = {
        **settings.DOCUMENT_INTAKE,
        "BANK_ROWS_FROM_TEXT": True,
        "BANK_MODEL_BY_PAGE": True,
        "OCR_ENABLED": True,
    }
    monkeypatch.setattr(sources, "ocr_images", lambda images: "")


def ocr_reads(monkeypatch, *pages: str) -> None:
    words = [ocr_layout.words_from_tsv(page, DPI) for page in pages]
    monkeypatch.setattr(sources, "ocr_pdf_words", lambda data: words)


def model_page(*rows: tuple[str, str, str | None, str | None, str | None]) -> dict[str, Any]:
    return {
        "summary": {},
        "transactions": [
            {"date": d, "description": t, "withdrawal": w, "deposit": c, "balance": b}
            for d, t, w, c, b in rows
        ],
    }


def test_scan_read_by_column_without_the_model(user, monkeypatch) -> None:
    ocr_reads(monkeypatch, scan_page(PAGE_1, HEADER), scan_page(PAGE_2, []))
    provider = BankPages()
    result = run(user, scanned_pdf(2), provider)

    assert provider.asked == []
    assert lines(result) == [
        ("Payroll deposit", None, Decimal("1200.00")),
        ("Rent payment", Decimal("1000.00"), None),
        ("Customer transfer", None, Decimal("450.00")),
        ("Monthly fee", Decimal("12.50"), None),
    ]
    data = result.structured_data
    assert data["opening_balance"] == "500.00"
    assert data["closing_balance"] == "1137.50"
    assert data["extraction"]["primary"] == "ocr_positions"
    assert data["extraction"]["quality"]["status"] == "extraction_success"
    assert data["bank"]["rows_from_text"] is False  # OCR totals: warnings, not errors
    assert result.model_name == "ocr-text"


def test_only_the_page_ocr_misread_goes_to_the_vision_model(user, monkeypatch) -> None:
    misread = [PAGE_2[0], ("Mar 31", "Monthly fee", "42.50", "", "1,137.50")]  # 1 read as 4
    ocr_reads(monkeypatch, scan_page(PAGE_1, HEADER), scan_page(misread, []))
    provider = BankPages(
        {
            2: model_page(
                ("Mar 9", "Customer transfer", None, "450.00", "1,150.00"),
                ("Mar 31", "Monthly fee", "12.50", None, "1,137.50"),
            )
        }
    )
    result = run(user, scanned_pdf(2), provider)

    assert provider.asked == [2]
    data = result.structured_data
    assert data["extraction"]["primary"] == "ocr_positions"
    assert data["extraction"]["fallback"]["outcome"] == "used"
    assert data["extraction"]["quality"]["status"] == "extraction_success"
    assert lines(result)[-1] == ("Monthly fee", Decimal("12.50"), None)
    assert data["bank"]["rows_from_text"] is False


def test_a_page_the_model_returns_empty_does_not_replace_the_ocr_rows(user, monkeypatch) -> None:
    misread = [PAGE_2[0], ("Mar 31", "Monthly fee", "42.50", "", "1,137.50")]
    ocr_reads(monkeypatch, scan_page(PAGE_1, HEADER), scan_page(misread, []))
    result = run(user, scanned_pdf(2), BankPages({2: model_page()}))

    data = result.structured_data
    assert data["extraction"]["fallback"]["outcome"] == "kept_text"
    assert len(lines(result)) == 4
    assert data["extraction"]["quality"]["status"] == "extraction_partial"


def test_vision_model_down_keeps_the_ocr_reading_for_review(user, monkeypatch) -> None:
    misread = [PAGE_2[0], ("Mar 31", "Monthly fee", "42.50", "", "1,137.50")]
    ocr_reads(monkeypatch, scan_page(PAGE_1, HEADER), scan_page(misread, []))

    class Down(BankPages):
        def complete_json(self, request):  # type: ignore[no-untyped-def]
            raise ExtractionError("Ollama failed twice while reading a page image.")

    result = run(user, scanned_pdf(2), Down())

    data = result.structured_data
    assert data["extraction"]["fallback"]["outcome"] == "failed"
    assert len(lines(result)) == 4  # the document is not failed: a person checks page 2
    issue = result.issues.get(rule_code="extraction_fallback_failed")
    assert "the scan's OCR text" in issue.message
    assert "PDF text" not in issue.message


def test_scan_without_a_heading_goes_to_the_vision_model_as_before(user, monkeypatch) -> None:
    ocr_reads(monkeypatch, tsv([_words("Scotiabank statement of account", DATE_X)]))
    provider = BankPages({1: model_page(("Mar 3", "Payroll deposit", None, "1,200.00", None))})
    result = run(user, scanned_pdf(1), provider)

    assert provider.asked == [1]
    assert result.structured_data["extraction"]["primary"] == "vision"


def test_tesseract_failing_does_not_fail_the_extraction(user, monkeypatch) -> None:
    def broken(data: bytes) -> list:
        raise OSError("tesseract not found")

    monkeypatch.setattr(sources, "ocr_pdf_words", broken)
    provider = BankPages({1: model_page(("Mar 3", "Payroll deposit", None, "1,200.00", None))})
    result = run(user, scanned_pdf(1), provider)

    assert provider.asked == [1]
    assert result.structured_data["extraction"]["primary"] == "vision"


@pytest.mark.parametrize("setting", ["BANK_ROWS_FROM_OCR", "OCR_ENABLED"])
def test_the_scan_reader_can_be_turned_off(user, settings, monkeypatch, setting) -> None:
    settings.DOCUMENT_INTAKE = {**settings.DOCUMENT_INTAKE, setting: False}

    def must_not_run(data: bytes) -> list:
        raise AssertionError("the scan was read by position although turned off")

    monkeypatch.setattr(sources, "ocr_pdf_words", must_not_run)
    provider = BankPages({1: model_page(("Mar 3", "Payroll deposit", None, "1,200.00", None))})
    run(user, scanned_pdf(1), provider)
    assert provider.asked == [1]


def test_digital_statements_are_never_read_by_ocr(user, monkeypatch) -> None:
    from document_intake.tests.card_fixtures import make_pdf
    from document_intake.tests.e2e.test_bank_statement import OVERDRAFT_TEXT

    def must_not_run(data: bytes) -> list:
        raise AssertionError("a digital PDF was read by OCR")

    monkeypatch.setattr(sources, "ocr_pdf_words", must_not_run)
    result = run(user, make_pdf(OVERDRAFT_TEXT), BankPages())
    assert result.structured_data["extraction"]["primary"] == "pdf_text"
    assert "extraction_fallback_failed" not in codes(result)


# ------------------------------------------------------------- what OCR gets wrong


def test_a_heading_word_ocr_misread_still_starts_the_list(user, monkeypatch) -> None:
    """Page 2's "Balance" read as "Batance": its first rows, printed before any date, are
    kept (they were left out when the heading was not recognised)."""
    undated = [("", "Customer transfer", "", "450.00", "1,150.00"), PAGE_2[1]]
    ocr_reads(monkeypatch, scan_page(PAGE_1, HEADER), scan_page(undated, [], balance="Batance"))
    provider = BankPages()
    result = run(user, scanned_pdf(2), provider)

    assert provider.asked == []
    assert len(lines(result)) == 4
    assert lines(result)[2] == ("Customer transfer", None, Decimal("450.00"))
    assert result.structured_data["extraction"]["quality"]["status"] == "extraction_success"


def test_a_speck_under_an_amount_column_does_not_hide_the_row(user, monkeypatch) -> None:
    specked = [PAGE_1[0], PAGE_1[1], ("Mar 5", "Rent payment", "1,000.00", ",", "700.00")]
    ocr_reads(monkeypatch, scan_page(specked, HEADER), scan_page(PAGE_2, []))
    provider = BankPages()
    result = run(user, scanned_pdf(2), provider)

    assert provider.asked == []
    assert ("Rent payment", Decimal("1000.00"), None) in lines(result)
    assert len(lines(result)) == 4


def test_an_amount_inside_a_description_is_not_a_row(user, monkeypatch) -> None:
    """ "Service fee 4 items @ 0.75" on the line above its amount: one row of 3.00."""
    page_1 = [
        *PAGE_1,
        ("Mar 6", "Service fee 4 items @ 0.75", "", "", ""),
        ("", "", "3.00", "", "697.00"),
    ]
    page_2 = [
        ("Mar 9", "Customer transfer", "", "450,00", "1,147.00"),
        ("Mar 31", "Monthly fee", "12.50", "", "1,134.50"),
    ]
    ocr_reads(monkeypatch, scan_page(page_1, HEADER), scan_page(page_2, []))
    provider = BankPages()
    result = run(user, scanned_pdf(2), provider)

    assert provider.asked == []
    found = lines(result)
    fee = next(line for line in found if line[1] == Decimal("3.00"))
    assert "Service fee 4 items @ 0.75" in fee[0]
    assert len(found) == 5
    assert all(debit != Decimal("0.75") for _, debit, _ in found)


@pytest.mark.parametrize(
    ("read", "heading", "close"),
    [
        ("batance", "balance", True),  # one letter changed
        ("balanc", "balance", True),  # one left out
        ("depossits", "deposits", True),  # one added
        ("balances", "balance", True),
        ("batanee", "balance", False),  # two changed
        ("dote", "date", False),  # short words must match exactly
        ("balance", "balance", False),  # exact matches are found without this
    ],
)
def test_one_letter_off(read: str, heading: str, close: bool) -> None:
    assert bank_layout._one_letter_off(read, heading) is (close and read != heading)


def test_digital_headings_are_matched_exactly() -> None:
    headings = {"balance": ["Balance"], "debit": ["Debit"], "credit": ["Credit"]}
    line = [
        bank_layout.Word("Date", 40, 60),
        bank_layout.Word("Debit", 300, 330),
        bank_layout.Word("Credit", 390, 420),
        bank_layout.Word("Batance", 500, 540),
    ]
    headings["date"] = ["Date"]
    assert bank_layout.heading_columns(line, headings) is None
    assert bank_layout.heading_columns(line, headings, fuzzy=True) is not None


# A scan whose grey heading band OCR does not read (seen on a Scotiabank business account):
# the vision model copies every page, and sometimes copies the lines under a row
# ("602587600000 00001", "CHASE PAYMENTECH") as rows of their own.
def test_lines_under_a_row_the_model_copies_separately_are_not_transactions(
    user, monkeypatch
) -> None:
    ocr_reads(monkeypatch, tsv([_words("Harbour Bank statement of account", DATE_X)]))
    page = model_page(
        ("1229", "BALANCE FORWARD", None, None, "500.00"),
        (None, "DEPOSIT", None, "922.68", None),
        (None, "602587600000 00001", None, None, None),
        (None, "CARD DEP CR", "", None, " "),
        (None, "INSURANCE", "98.15", None, None),
        (None, "NORTHSHORE BROKERS", None, None, None),
        ("0102", "SERVICE CHARGE", "48.00", None, "1,276.53"),
    )
    result = run(user, scanned_pdf(1), BankPages({1: page}))

    rows = result.structured_data["transactions"]
    assert [row["description"] for row in rows] == [
        "DEPOSIT 602587600000 00001 CARD DEP CR",
        "INSURANCE NORTHSHORE BROKERS",
        "SERVICE CHARGE",
    ]
    assert lines(result) == [
        ("DEPOSIT 602587600000 00001 CARD DEP CR", None, Decimal("922.68")),
        ("INSURANCE NORTHSHORE BROKERS", Decimal("98.15"), None),
        ("SERVICE CHARGE", Decimal("48.00"), None),
    ]
    assert "rows_without_amount" not in str(result.structured_data["extraction"])


def test_a_line_with_an_amount_the_model_wrote_unreadably_stays_a_row(user, monkeypatch) -> None:
    ocr_reads(monkeypatch, tsv([_words("Harbour Bank statement of account", DATE_X)]))
    page = model_page(
        ("1229", "BALANCE FORWARD", None, None, "500.00"),
        (None, "DEPOSIT", None, "922.68", None),
        (None, "TRANSFER FROM", None, "1000;00", None),  # OCR-like misread: not text only
        ("0102", "OVERDRAFT FEE", None, None, None),  # a date of its own: not text only
    )
    result = run(user, scanned_pdf(1), BankPages({1: page}))

    rows = result.structured_data["transactions"]
    assert [row["description"] for row in rows] == ["DEPOSIT", "TRANSFER FROM", "OVERDRAFT FEE"]
    assert "rows_without_amount" in str(result.structured_data["extraction"])


def test_a_text_line_without_a_row_before_it_on_the_page_is_kept_as_before(
    user, monkeypatch
) -> None:
    ocr_reads(
        monkeypatch,
        tsv([_words("Harbour Bank statement of account", DATE_X)]),
        tsv([_words("Harbour Bank statement of account", DATE_X)]),
    )
    first = model_page((None, "DEPOSIT", None, "922.68", "1,422.68"))
    second = model_page(
        ("0104", "BALANCE FORWARD", None, None, "1,422.68"),
        (None, "PAYROLL CREDIT", None, None, None),  # after a balance line, not after a row
    )
    result = run(user, scanned_pdf(2), BankPages({1: first, 2: second}))

    rows = result.structured_data["transactions"]
    assert [row["description"] for row in rows] == ["DEPOSIT", "PAYROLL CREDIT"]
