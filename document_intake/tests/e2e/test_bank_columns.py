"""Bank statements read by column position: a layout the text reader does not know, read
without new code and without the model. Names and amounts are invented."""

from __future__ import annotations

import io
from decimal import Decimal

import pytest
from reportlab.lib.pagesizes import letter
from reportlab.pdfgen import canvas

from document_intake.extraction import bank_layout, sources
from document_intake.tests.card_fixtures import make_pdf
from document_intake.tests.e2e.test_bank_statement import OVERDRAFT_TEXT, BankPages, lines, run

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _page_by_page(settings) -> None:
    settings.DOCUMENT_INTAKE = {
        **settings.DOCUMENT_INTAKE,
        "BANK_ROWS_FROM_TEXT": True,
        "BANK_MODEL_BY_PAGE": True,
        "OCR_ENABLED": False,
    }


# Right edges of the amount columns, left edges of the others.
DATE_X, DESCRIPTION_X, DEBIT_X, CREDIT_X, BALANCE_X = 40, 90, 330, 420, 540


def column_pdf(pages: list[list[tuple[str, str, str, str, str]]], header: str = "") -> bytes:
    """A statement drawn in columns: (date, description, debit, credit, balance) per row,
    amounts right-aligned under their headings like a real bank PDF."""
    out = io.BytesIO()
    pdf = canvas.Canvas(out, pagesize=letter)
    for rows in pages:
        pdf.setFont("Helvetica", 8)
        y = 760
        for line in header.splitlines():
            pdf.drawString(DATE_X, y, line)
            y -= 12
        pdf.drawString(DATE_X, y, "Date")
        pdf.drawString(DESCRIPTION_X, y, "Description")
        pdf.drawRightString(DEBIT_X, y, "Debit")
        pdf.drawRightString(CREDIT_X, y, "Credit")
        pdf.drawRightString(BALANCE_X, y, "Balance")
        for date, description, debit, credit, balance in rows:
            y -= 12
            pdf.drawString(DATE_X, y, date)
            pdf.drawString(DESCRIPTION_X, y, description)
            pdf.drawRightString(DEBIT_X, y, debit)
            pdf.drawRightString(CREDIT_X, y, credit)
            pdf.drawRightString(BALANCE_X, y, balance)
        pdf.showPage()
    pdf.save()
    return out.getvalue()


# Balances with "CR" (in funds) and "DR" (overdrawn) after them: no line ends in an amount,
# so the text reader finds no rows.
CR_DR_ROWS = [
    ("Mar 1", "Opening balance", "", "", "500.00 CR"),
    ("Mar 3", "Payroll deposit", "", "1,200.00", "1,700.00 CR"),
    ("Mar 5", "Rent payment", "2,000.00", "", "300.00 DR"),
    ("Mar 9", "Customer transfer", "", "450.00", "150.00 CR"),
    ("Mar 31", "Monthly fee", "12.50", "", "137.50 CR"),
]
HEADER = "Lakeshore Savings Bank\nStatement period March 1 to March 31, 2026"


def test_new_layout_is_read_by_column_without_the_model(user) -> None:
    provider = BankPages()
    result = run(user, column_pdf([CR_DR_ROWS], HEADER), provider)

    assert provider.asked == []
    assert lines(result) == [
        ("Payroll deposit", None, Decimal("1200.00")),
        ("Rent payment", Decimal("2000.00"), None),
        ("Customer transfer", None, Decimal("450.00")),
        ("Monthly fee", Decimal("12.50"), None),
    ]
    data = result.structured_data
    assert data["opening_balance"] == "500.00"
    assert data["closing_balance"] == "137.50"
    assert data["transactions"][1]["balance"] == "-300.00"  # "DR": overdrawn
    assert data["transactions"][0]["date"] == "2026-03-03"
    assert data["extraction"]["primary"] == "pdf_positions"
    assert data["extraction"]["quality"]["status"] == "extraction_success"
    assert {row["decided_by"] for row in data["transactions"]} == {"balance"}


def test_a_statement_the_text_reads_is_never_read_by_position(user, monkeypatch) -> None:
    def must_not_run(data: bytes) -> list:
        raise AssertionError("the column reader ran for a statement the text reads")

    monkeypatch.setattr(sources, "read_pdf_chars", must_not_run)
    result = run(user, make_pdf(OVERDRAFT_TEXT), BankPages())

    assert result.structured_data["extraction"]["primary"] == "pdf_text"
    assert result.structured_data["extraction"]["quality"]["status"] == "extraction_success"


def test_a_failing_column_reader_does_not_fail_the_extraction(user, monkeypatch) -> None:
    def broken(*args: object) -> list:
        raise RuntimeError("bug")

    monkeypatch.setattr(bank_layout, "pages_from_positions", broken)
    page = {
        "summary": {"opening_balance": "500.00", "closing_balance": "137.50"},
        "rows": [
            {
                "date": "Mar 3",
                "description": "Payroll deposit",
                "withdrawal": None,
                "deposit": "1,200.00",
                "balance": None,
            },
        ],
    }
    provider = BankPages({1: page})
    result = run(user, column_pdf([CR_DR_ROWS], HEADER), provider)

    # As before the column reader existed: the layout goes to the model page by page.
    assert provider.asked == [1]
    assert result.structured_data["extraction"]["primary"] == "model_pages"


def test_the_column_reader_can_be_turned_off(user, settings) -> None:
    settings.DOCUMENT_INTAKE = {**settings.DOCUMENT_INTAKE, "BANK_ROWS_FROM_POSITIONS": False}
    page = {"summary": {}, "rows": []}
    provider = BankPages({1: page})
    run(user, column_pdf([CR_DR_ROWS], HEADER), provider)
    assert provider.asked == [1]


# ------------------------------------------------------------------- the reader itself


def chars(text: str, x: float, top: float = 100.0, width: float = 5.0) -> list[dict]:
    """Characters of ``text`` from ``x``, each ``width`` wide; a space is a 2-point gap, as
    in an 8-point font."""
    found = []
    for char in text:
        if char == " ":
            x += 2
            continue
        found.append({"text": char, "x0": x, "x1": x + width, "top": top, "bottom": top + 8})
        x += width
    return found


HEADINGS = {
    "balance": ["balance"],
    "debit": ["withdrawals", "debit", "debited"],
    "credit": ["deposits", "credit", "credited"],
    "amount": ["amount", "amounts"],
    "date": ["date"],
    "description": ["description"],
}


def test_an_amount_against_the_date_is_split_and_od_kept() -> None:
    line = [*chars("22.01JUN02", 300), *chars("20,528.92OD", 400)]
    assert [w.text for w in bank_layout.words(line)] == ["22.01", "JUN02", "20,528.92OD"]


def test_heading_on_two_lines() -> None:
    above = bank_layout.words([*chars("Amounts debited", 200), *chars("Amounts credited", 300)])
    below = bank_layout.words(
        [
            *chars("Date", 10),
            *chars("Description", 60),
            *chars("from you", 200),
            *chars("to you", 300),
            *chars("Balance", 420),
        ]
    )
    assert bank_layout.heading_columns(below, HEADINGS) is None
    stacked = sorted([*above, *below], key=lambda word: word.x0)
    columns = bank_layout.heading_columns(stacked, HEADINGS)
    assert columns is not None
    assert [column.kind for column in columns] == [
        "date",
        "description",
        "debit",
        "credit",
        "balance",
    ]


def test_an_account_summary_table_is_not_a_heading() -> None:
    summary = bank_layout.words(
        [
            *chars("Opening balance", 10),
            *chars("Total debited", 120),
            *chars("Total credited", 220),
            *chars("Closing balance", 320),
        ]
    )
    assert bank_layout.heading_columns(summary, HEADINGS) is None


def test_row_written_for_the_text_reader() -> None:
    heading = bank_layout.words(
        [
            *chars("Date", 10),
            *chars("Description", 60),
            *chars("Withdrawals", 200),
            *chars("Deposits", 300),
            *chars("Balance", 400),
        ]
    )
    columns = bank_layout.heading_columns(heading, HEADINGS)
    assert columns is not None
    row = bank_layout.words(
        [*chars("Mar 5", 10), *chars("Rent", 60), *chars("2,000.00", 215), *chars("300.00DR", 400)]
    )
    assert bank_layout.row_line(row, columns) == "Mar 5 Rent 2,000.00 - -300.00"
    text_only = bank_layout.words([*chars("continued description", 60)])
    assert bank_layout.row_line(text_only, columns) is None
