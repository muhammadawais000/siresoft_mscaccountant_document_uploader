"""The model's summary of a bank statement, checked against the page's own text."""

from __future__ import annotations

import pytest

from document_intake.extraction import bank_processor as bank

# An invented statement whose account number is cut at a dash by a narrow box.
PAGE = """FIRST BANK OF EXAMPLE
Statement period Account No.
JANE DOE 2003-10-09 to 2003-11-08 00005-
1 MAIN ST APT 27 123-456-7
Date Description Ref. Withdrawals Deposits Balance
2003-10-08 Previous balance 0.55
2003-10-14 Payroll Deposit - HOTEL 694.81 695.36
2003-10-14 Web Bill Payment 9685 200.00 495.36
2003-10-15 Cheque No. 15 100.00 395.36
*** Totals *** 1,515.63 1,442.61"""


def test_what_the_statement_does_not_print_is_not_kept() -> None:
    model = {"account_last4": "1234", "count_debits": 15, "count_credits": 14, "currency": "CAD"}
    assert bank.check_model_summary(model, [PAGE]) == {"account_last4": "4567", "currency": "CAD"}
    assert model["count_debits"] == 15  # the caller's dict is left alone


def test_the_text_reader_takes_the_whole_account_number() -> None:
    assert bank.read_summary([PAGE])["account_last4"] == "4567"
    one_line = PAGE.replace("00005-\n1 MAIN ST APT 27 ", "00005-")
    assert bank.read_summary([one_line])["account_last4"] == "4567"
    inline = "Account number: 00005-\n123-456-7"
    assert bank.read_summary([inline])["account_last4"] == "4567"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Account XXXX 4821", "4821"),
        ("Account 12-34 4821", "4821"),
        ("Account 48-21", "4821"),
        ("Savings 48215", None),  # inside a longer number: not its end
        ("Paid 4821.00", None),
        ("", "4821"),  # nothing to check it against
    ],
)
def test_an_account_number_nowhere_in_the_text_is_left_blank(text, expected) -> None:
    assert (
        bank.check_model_summary({"account_last4": "4821"}, [text]).get("account_last4") == expected
    )


@pytest.mark.parametrize(
    "page",
    ["Account No.\nCall 416-555-1234\nX 4821", "Account No. 2003-10-09\nX 4821"],
)
def test_a_phone_number_or_a_date_is_not_an_account(page) -> None:
    assert bank.check_model_summary({"account_last4": "4821"}, [page])["account_last4"] == "4821"


@pytest.mark.parametrize(
    "line",
    [
        "Total deposits & credits (4) + 1,442.61",
        "Number of deposits: 4",
        "4 deposits",
        "Deposits 4 1,442.61",
        "Total credits 4 1,442.61",
    ],
)
def test_a_printed_count_is_kept(line) -> None:
    assert bank.check_model_summary({"count_credits": 4}, [line]) == {"count_credits": 4}


@pytest.mark.parametrize(
    "line", ["Oct 4 Payroll deposit 10.00", "Total deposits 4.00", "2003-10-4 Deposit", "Page 4"]
)
def test_another_number_is_not_a_count(line) -> None:
    assert bank.check_model_summary({"count_credits": 4}, [line]) == {}
