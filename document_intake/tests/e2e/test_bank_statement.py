"""Bank statements: rows from the PDF text, or copied by the model page by page, and
withdrawals / deposits decided by code from the printed balances. Names are invented."""

from __future__ import annotations

import re
from decimal import Decimal
from typing import Any

import pytest

from document_intake.extraction import bank_processor as bank
from document_intake.extraction import schemas
from document_intake.models import DocType, ExtractionMethod
from document_intake.providers.base import ExtractionProvider, ModelRequest, ModelResponse
from document_intake.services.extraction import run_extraction
from document_intake.tests.card_fixtures import make_pdf
from document_intake.tests.factories import DocumentFactory
from document_intake.tests.unit.test_sources import scanned_pdf

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _page_by_page(settings) -> None:
    settings.DOCUMENT_INTAKE = {
        **settings.DOCUMENT_INTAKE,
        "BANK_ROWS_FROM_TEXT": True,
        "BANK_MODEL_BY_PAGE": True,
        "OCR_ENABLED": False,
    }


class BankPages(ExtractionProvider):
    """Answers each "This is page N" request with that page's copy."""

    name = "fake"

    def __init__(self, pages: dict[int, dict[str, Any]] | None = None) -> None:
        self.pages = pages or {}
        self.asked: list[int] = []

    def model_for(self, *, vision: bool) -> str:
        return "fake-vision" if vision else "fake-text"

    def complete_json(self, request: ModelRequest) -> ModelResponse:
        assert request.schema is schemas.BANK_PAGE_SCHEMA
        match = re.search(r"This is page (\d+) of", request.user)
        assert match
        number = int(match[1])
        self.asked.append(number)
        return ModelResponse(self.pages[number], self.model_for(vision=request.vision), 1)


def summary(**values: Any) -> dict[str, Any]:
    keys = bank.BankSummary.model_fields
    return {key: values.get(key) for key in keys}


def row(date=None, description="", withdrawal=None, deposit=None, balance=None) -> dict:
    return {
        "date": date,
        "description": description,
        "withdrawal": withdrawal,
        "deposit": deposit,
        "balance": balance,
    }


def run(user, content: bytes, provider: ExtractionProvider):
    doc = DocumentFactory(uploaded_by=user, content=content, doc_type=DocType.BANK_STATEMENT)
    result = run_extraction(doc.id, provider)
    assert result is not None
    return result


def lines(result) -> list[tuple[str, Decimal | None, Decimal | None]]:
    return [
        (line.description, line.debit, line.credit) for line in result.lines.order_by("line_no")
    ]


def codes(result) -> list[str]:
    return sorted(issue.rule_code for issue in result.issues.all())


# A business account in overdraft, every row with its balance (like BMO).
OVERDRAFT_TEXT = [
    [
        "Northern Trust Bank Business Banking statement",
        "For the period ending January 31, 2026",
        "Business Account #12345678-901",
        "Transaction details",
        "Date Description Amounts debited Amounts credited Balance($)",
        "Dec31 Opening balance -1,500.00",
        "Jan03 Card settlement,VI0103 768.37 -731.63",
        "Jan03 Cheque,NO.316 620.01 -1,351.64",
        "Jan04 Pre-Authorized Payment,HYDRO 105.20 -1,456.84",
        "BPY/FAC",
        "Jan05 e-Transfer received 2,000.00 543.16",
        "continued",
        "Page 1 of 2",
    ],
    [
        "Transaction details (continued)",
        "Date Description Amounts debited Amounts credited Balance($)",
        "Jan31 Plan fee 22.50 520.66",
        "Jan31 Interest paid 0.66 521.32",
        "Jan31 Closing totals 747.71 2,769.03",
        "Page 2 of 2",
        "Cheque#316 620.01",
    ],
]


def test_rows_read_from_text_without_the_model(user) -> None:
    provider = BankPages()
    result = run(user, make_pdf(OVERDRAFT_TEXT), provider)

    assert provider.asked == []
    assert result.model_name == "pdf-text"
    assert result.extraction_method == ExtractionMethod.PDF_TEXT
    assert lines(result) == [
        ("Card settlement,VI0103", None, Decimal("768.37")),
        ("Cheque,NO.316", Decimal("620.01"), None),
        ("Pre-Authorized Payment,HYDRO BPY/FAC", Decimal("105.20"), None),
        ("e-Transfer received", None, Decimal("2000.00")),
        ("Plan fee", Decimal("22.50"), None),
        ("Interest paid", None, Decimal("0.66")),
    ]
    data = result.structured_data
    assert data["opening_balance"] == "-1500.00"
    assert data["closing_balance"] == "521.32"
    assert data["statement_period_end"] == "2026-01-31"
    assert data["account_last4"] == "8901"
    assert data["transactions"][0]["date"] == "2026-01-03"
    assert data["bank"]["printed_totals"] == {
        "total_debits": "747.71",
        "total_credits": "2769.03",
    }
    # Balances, running balances and printed totals all agree: no issue about them.
    assert not {"balance_mismatch", "running_balance_mismatch", "bank_totals_mismatch"} & set(
        codes(result)
    )


# Withdrawals and deposits in their own columns, "-" for the empty one, a summary with counts.
COLUMNS_TEXT = [
    [
        "Maple Credit Union Account Statement",
        "For Sep 1 to Sep 30, 2026",
        "Account number: 10-70908",
        "Opening balance on Sep 1, 2026 $5,000.00",
        "Total deposits & credits (1) + 1,000.00",
        "Total cheques & debits (3) - 450.00",
        "Closing balance on Sep 30, 2026 = $5,550.00",
        "Date Description Withdrawals Deposits Balance",
        "09/01/2026 Opening Balance - - $5,000.00",
        "09/02/2026 Electric Bill Payment $250.00 - $4,750.00",
        "Movie Streaming",
        "09/05/2026 $150.00 - $4,600.00",
        "Subscription",
        "09/08/2026 Salary Deposit - $1,000.00 $5,600.00",
        "09/12/2026 Coffee Shop $50.00 - $5,550.00",
        "Copyright Maple Credit Union",
    ]
]


def test_printed_columns_and_wrapped_descriptions(user) -> None:
    result = run(user, make_pdf(COLUMNS_TEXT), BankPages())
    assert lines(result) == [
        ("Electric Bill Payment", Decimal("250.00"), None),
        ("Movie Streaming Subscription", Decimal("150.00"), None),
        ("Salary Deposit", None, Decimal("1000.00")),
        ("Coffee Shop", Decimal("50.00"), None),
    ]
    data = result.structured_data
    assert (data["statement_period_start"], data["statement_period_end"]) == (
        "2026-09-01",
        "2026-09-30",
    )
    assert data["account_last4"] == "0908"
    assert data["bank"]["printed_totals"] == {
        "total_credits": "1000.00",
        "total_debits": "450.00",
        "count_credits": 1,
        "count_debits": 3,
    }
    assert "bank_totals_mismatch" not in codes(result)


def test_printed_totals_that_do_not_match_are_reported(user) -> None:
    text = [[line.replace("- 450.00", "- 470.00") for line in COLUMNS_TEXT[0]]]
    result = run(user, make_pdf(text), BankPages())
    messages = [i.message for i in result.issues.filter(rule_code="bank_totals_mismatch")]
    assert messages == [
        "Withdrawals add up to 450.00, the statement shows 470.00 (difference 20.00)."
    ]
    assert result.issues.get(rule_code="bank_totals_mismatch").severity == "error"


# --------------------------------------------------------------------- scans


def scan_pages(all_withdrawals: bool) -> dict[int, dict[str, Any]]:
    """An RBC-like scan. With ``all_withdrawals`` the model makes the mistake seen on the
    server: every amount under withdrawals, and the last balance copied onto rows without
    one."""

    def r(date, text, amount, deposit, balance, copied):
        if all_withdrawals:
            return row(date, text, amount, None, balance or copied)
        return row(date, text, None if deposit else amount, amount if deposit else None, balance)

    page_1 = [
        row(None, "Opening balance", balance="46,335.20"),
        r("02 Jan", "Misc Payment DP001", "3,482.99", True, None, "46,335.20"),
        r(None, "Interac purchase WAREHOUSE", "486.44", False, None, "46,335.20"),
        r(None, "Fees/Dues TRADE BODY", "452.00", False, "48,879.75", None),
        r("03 Jan", "Misc Payment DP001", "1,824.34", True, "50,704.09", None),
        r("07 Jan", "e-Transfer sent", "843.69", False, None, "50,704.09"),
    ]
    page_2 = [
        r("07 Jan", "INTERAC e-Transfer fee", "1.50", False, "49,858.90", None),
        r("08 Jan", "Misc Payment DP001", "219.37", True, None, "49,858.90"),
        r(None, "Loan payment", "5,431.47", False, "44,646.80", None),
        row(None, "Closing balance", balance="44,646.80"),
    ]
    return {
        1: {
            "summary": summary(
                institution="Northern Trust Bank",
                period_start="2025-12-31",
                period_end="2026-01-31",
                opening_balance="$46,335.20",
                closing_balance="= $44,646.80",
                total_debits="- 7,215.10",
                total_credits="+ 5,526.70",
                debit_count=5,
                credit_count=3,
            ),
            "transactions": page_1,
        },
        2: {"summary": summary(), "transactions": page_2},
    }


EXPECTED_SCAN = [
    ("Misc Payment DP001", None, Decimal("3482.99")),
    ("Interac purchase WAREHOUSE", Decimal("486.44"), None),
    ("Fees/Dues TRADE BODY", Decimal("452.00"), None),
    ("Misc Payment DP001", None, Decimal("1824.34")),
    ("e-Transfer sent", Decimal("843.69"), None),
    ("INTERAC e-Transfer fee", Decimal("1.50"), None),
    ("Misc Payment DP001", None, Decimal("219.37")),
    ("Loan payment", Decimal("5431.47"), None),
]


@pytest.mark.parametrize("all_withdrawals", [False, True])
def test_scan_directions_come_from_the_balances(user, all_withdrawals) -> None:
    provider = BankPages(scan_pages(all_withdrawals))
    result = run(user, scanned_pdf(2), provider)

    assert provider.asked == [1, 2]
    assert result.extraction_method == ExtractionMethod.VISION
    assert lines(result) == EXPECTED_SCAN
    # A balance copied onto a row that has none is not kept.
    balances = [line.balance for line in result.lines.order_by("line_no")]
    assert balances == [
        None,
        None,
        Decimal("48879.75"),
        Decimal("50704.09"),
        None,
        Decimal("49858.90"),
        None,
        Decimal("44646.80"),
    ]
    # Undated rows take the date printed above them, in the statement's year.
    dates = [str(line.date) for line in result.lines.order_by("line_no")]
    assert dates[:3] == ["2026-01-02"] * 3
    assert not {
        "balance_mismatch",
        "running_balance_mismatch",
        "bank_totals_mismatch",
    } & set(codes(result))


def test_equal_amounts_in_and_out_are_flagged(user) -> None:
    """5,504.54 out and 5,504.54 back in between two balances: both splits add up, so the
    printed column decides and, without one, the rows are marked for a check."""
    pages = {
        1: {
            "summary": summary(period_end="2024-01-31"),
            "transactions": [
                row("1229", "BALANCE FORWARD", balance="66473.65-"),
                row(None, "DEPOSIT", withdrawal="922.68"),
                row(None, "RENT/LEASES", withdrawal="5504.54"),
                row("0102", "RETURNED NSF CHEQUE", withdrawal="5504.54", balance="65550.97-"),
                row(None, "SERVICE CHARGE", withdrawal="48.00"),
                row("0103", "DEPOSIT", deposit="100.00", balance="65498.97-"),
            ],
        }
    }
    result = run(user, scanned_pdf(1), BankPages(pages))
    got = lines(result)
    assert got[0] == ("DEPOSIT", None, Decimal("922.68"))
    assert got[3:] == [
        ("SERVICE CHARGE", Decimal("48.00"), None),
        ("DEPOSIT", None, Decimal("100.00")),
    ]
    flagged = {
        issue.line_no
        for issue in result.issues.all()
        if "do not confirm whether this is a withdrawal" in issue.message
    }
    assert flagged == {2, 3}
    # Scotia prints the date with the day's last balance: earlier rows take that date.
    dates = [str(line.date) for line in result.lines.order_by("line_no")]
    assert dates == ["2024-01-02", "2024-01-02", "2024-01-02", "2024-01-03", "2024-01-03"]
    data = result.structured_data
    assert (data["opening_balance"], data["closing_balance"]) == ("-66473.65", "-65498.97")


def test_single_request_when_page_flow_is_off(user, settings) -> None:
    from document_intake.tests.fakes import BANK_STATEMENT, FakeProvider

    settings.DOCUMENT_INTAKE = {
        **settings.DOCUMENT_INTAKE,
        "BANK_ROWS_FROM_TEXT": False,
        "BANK_MODEL_BY_PAGE": False,
    }
    provider = FakeProvider(BANK_STATEMENT)
    result = run(user, make_pdf(OVERDRAFT_TEXT), provider)
    (request,) = provider.requests
    assert request.schema is schemas.STATEMENT_SCHEMA
    assert result.structured_data == BANK_STATEMENT


# --------------------------------------------------------------------- units


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            "Cheque,NO.316 620.01 -1,351.64",
            ("Cheque,NO.316", [Decimal("620.01"), Decimal("-1351.64")]),
        ),
        ("Coffee $50.00 - $5,550.00", ("Coffee", [Decimal("50.00"), None, Decimal("5550.00")])),
        (
            "Fee 1 Dr @ 1.25 1.25 48,464.25",
            ("Fee 1 Dr @ 1.25", [Decimal("1.25"), Decimal("48464.25")]),
        ),
        ("RENT 5504.54 65628.54-", ("RENT", [Decimal("5504.54"), Decimal("-65628.54")])),
        ("MSP/DIV", ("MSP/DIV", [])),
    ],
)
def test_trailing_amounts(text, expected) -> None:
    assert bank._trailing(text) == expected


@pytest.mark.parametrize(
    ("printed", "expected"),
    [
        ("Jan03", "2026-01-03"),
        ("02 Jan", "2026-01-02"),
        ("Dec31", "2025-12-31"),
        ("1229", "2025-12-29"),
        ("0102", "2026-01-02"),
        ("07/02/2026", "2026-07-02"),
        ("Sep 29", "2025-09-29"),
        ("", None),
        ("garbage", None),
    ],
)
def test_printed_dates(printed, expected) -> None:
    from datetime import date

    found = bank.to_date(printed, date(2026, 1, 31))
    assert (found.isoformat() if found else None) == expected


def test_ocr_amount_lookup_is_lenient() -> None:
    has = bank.text_amounts("DEPOSIT 46138\nRENT 5504,54]\nBAL 66473)\\65-\nX 1,824.34")
    assert has is not None
    for amount in ("461.38", "5504.54", "66473.65", "1824.34"):
        assert has(Decimal(amount))
    assert not has(Decimal("461.39"))
    assert bank.text_amounts("   ") is None


def test_text_rows_that_do_not_add_up_are_read_by_the_model_too(user) -> None:
    """A layout code reads only in part (here a row's amount is printed on the next line):
    the model copies the pages as well, and the reading the balances explain is kept."""
    text = [
        [
            "Northern Trust Bank Business Banking statement",
            "For the period ending January 31, 2026",
            "Date Description Amounts debited Amounts credited Balance($)",
            "Dec31 Opening balance 1,000.00",
            "Jan03 Deposit 200.00 1,200.00",
            "Jan04 Cheque,NO.12 1,150.00",
            "50.00",
        ]
    ]
    pages = {
        1: {
            "summary": summary(period_end="2026-01-31", opening_balance="1,000.00"),
            "transactions": [
                row("Dec31", "Opening balance", balance="1,000.00"),
                row("Jan03", "Deposit", deposit="200.00", balance="1,200.00"),
                row("Jan04", "Cheque,NO.12", withdrawal="50.00", balance="1,150.00"),
            ],
        }
    }
    provider = BankPages(pages)
    result = run(user, make_pdf(text), provider)
    assert provider.asked == [1]
    assert lines(result) == [
        ("Deposit", None, Decimal("200.00")),
        ("Cheque,NO.12", Decimal("50.00"), None),
    ]
    assert result.model_name == "fake-text"


# The date after the amount, a balance only at a day's end, "OD" for an overdrawn balance,
# and a deposit printed against the date (like TD). Eighteen rows on one day: more than
# every split can be tried for, so the printed columns are accepted when they add up.
def _date_last_rows() -> list[str]:
    deposits = [f"CARD DEPOSIT {n:02d} 10.00JUN02" for n in range(10)]
    fees = [f"CARD FEE {n:02d} 5.00 JUN02" for n in range(7)]
    return [*deposits, *fees, "CARD FEE 07 5.00 JUN02 940.00OD"]


DATE_LAST_TEXT = [
    [
        "MAPLE TRUST",
        "Statement of Account Account Type Statement From - To",
        "Branch No. Account No. MAY 30/26 - JUN 30/26",
        "BUSINESS CHEQUING",
        "1234 1234-5678901 EVERY DAY 1 2",
        "DESCRIPTION CHEQUE/DEBIT DEPOSIT/CREDIT DATE BALANCE",
        "BALANCE FORWARD MAY30 1,000.00OD",
        *_date_last_rows(),
        "TRANSFER FROM SAVINGS 1,000.00JUN03 60.00",
        "No. Amount",
        "0 CHQS ENCLOSED NEXT STATEMENT DATE IS JUL 31/26",
        "MONTHLY AVER. CR. BAL. $0.00",
    ],
    [
        "DESCRIPTION CHEQUE/DEBIT DEPOSIT/CREDIT DATE BALANCE",
        "BALANCE FORWARD JUN03 60.00",
        "MONTHLY PLAN FEE 9.00 JUN30 51.00",
        "0 CHQS ENCLOSED NEXT STATEMENT DATE IS JUL 31/26",
    ],
]


def test_date_after_the_amount_and_overdrawn_balances(user) -> None:
    provider = BankPages()
    result = run(user, make_pdf(DATE_LAST_TEXT), provider)

    assert provider.asked == []
    found = lines(result)
    assert len(found) == 20
    assert found[0] == ("CARD DEPOSIT 00", None, Decimal("10.00"))
    assert found[10] == ("CARD FEE 00", Decimal("5.00"), None)
    assert found[-2] == ("TRANSFER FROM SAVINGS", None, Decimal("1000.00"))
    assert found[-1] == ("MONTHLY PLAN FEE", Decimal("9.00"), None)
    data = result.structured_data
    assert data["opening_balance"] == "-1000.00"
    assert data["closing_balance"] == "51.00"
    assert data["statement_period_start"] == "2026-05-30"
    assert data["statement_period_end"] == "2026-06-30"
    assert data["account_last4"] == "8901"
    assert data["transactions"][0]["date"] == "2026-06-02"
    assert {row["decided_by"] for row in data["transactions"][:18]} == {"column"}
    assert data["extraction"]["quality"]["status"] == "extraction_success"
    assert not {"balance_mismatch", "running_balance_mismatch"} & set(codes(result))


def test_date_last_line_shapes() -> None:
    assert bank._date_last("AMEX 9308 MSP 22.01JUN02") == "JUN02 AMEX 9308 MSP - 22.01 -"
    assert bank._date_last("TAX PYT FEE 4.00 JUN02 20,528.92OD") == (
        "JUN02 TAX PYT FEE 4.00 - -20,528.92"
    )
    assert bank._date_last("BALANCE FORWARD MAY30 13,692.80OD") == (
        "MAY30 BALANCE FORWARD -13,692.80"
    )
    # A balance overprinted by the page footer is dropped; the next page's forward has it.
    assert bank._date_last("EF0602 MSP 1,020.15JUN03 No. A1m8,o3u1n5t.98OD") == (
        "JUN03 EF0602 MSP - 1,020.15 -"
    )
    # Other banks' lines are left alone.
    for line in ("Sep 2 E-TRANSFER 100.00 41,026.18", "Opening balance JUN02", "Paid JUN02"):
        assert bank._date_last(line) == line


def test_long_stretch_whose_columns_do_not_add_up_is_not_accepted() -> None:
    rows = [
        bank.BankRow("JUN02", f"row {n}", Decimal("10.00"), None, 1, "credit") for n in range(18)
    ]
    rows[-1].balance = Decimal("100.00")  # the columns say +180.00
    result = bank.settle(rows, [], Decimal("0.00"), Decimal("100.00"))
    assert result.unbalanced == 1
    assert all(row.unbalanced for row in rows)
