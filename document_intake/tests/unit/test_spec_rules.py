"""Specification checks and journal entries (sections 3.1, 6, 7 and 9), without the database.

The figures are the specification's own examples; names are invented.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from document_intake.extraction import parsing, type_evidence
from document_intake.extraction.parsing import ParseError
from document_intake.models import DocType
from document_intake.services import journal
from document_intake.validators import FieldInput, LineInput, RuleConfig
from document_intake.validators.receipt import (
    check_balance_due,
    check_line_arithmetic,
    check_totals,
)

CFG = RuleConfig(today=date(2026, 12, 6))


def fields(**values: str) -> dict[str, FieldInput]:
    return {
        key: parsing.parse_header(key, value, "CAD").as_input(key) for key, value in values.items()
    }


# ------------------------------------------------------------------ section 9 checks


def test_receipt_total_counts_discount_tip_and_shipping() -> None:
    ok = fields(subtotal="290.00", discount="-10.00", hst="28.00", shipping="5.00", total="313.00")
    assert check_totals(ok, CFG) == []
    tip = fields(subtotal="34.00", hst="3.40", tip="5.00", total="42.40")
    assert check_totals(tip, CFG) == []


def test_a_total_that_does_not_add_up_names_every_part() -> None:
    [issue] = check_totals(
        fields(subtotal="290.00", discount="10.00", hst="28.00", total="318.00"), CFG
    )
    assert issue.rule_code == "total_mismatch"
    assert issue.message == (
        "Subtotal 290.00 - discount 10.00 + tax 28.00 = 308.00, but total is 318.00 "
        "(difference 10.00)."
    )


def test_the_old_message_is_unchanged_without_discount_tip_or_shipping() -> None:
    [issue] = check_totals(fields(subtotal="100.00", hst="13.00", total="120.00"), CFG)
    assert issue.message.startswith("Subtotal 100.00 + tax 13.00 = 113.00, but total is 120.00")


def test_quantity_times_unit_price_must_give_the_line_total() -> None:
    lines = [
        LineInput(1, quantity=Decimal("2"), unit_price=Decimal("8.50"), amount=Decimal("17.00")),
        LineInput(2, quantity=Decimal("12"), unit_price=Decimal("20"), amount=Decimal("250.00")),
        LineInput(3, amount=Decimal("4.25")),  # only a line total: nothing to check
    ]
    [issue] = check_line_arithmetic(lines, CFG)
    assert (issue.rule_code, issue.line_no, issue.severity) == (
        "line_arithmetic_mismatch",
        2,
        "warning",
    )
    assert "Quantity 12 x unit price 20 = 240.00, but the line total is 250.00." in issue.message


def test_balance_due_is_total_less_amount_paid() -> None:
    assert (
        check_balance_due(fields(total="308.00", amount_paid="0.00", balance_due="308.00"), CFG)
        == []
    )
    assert check_balance_due(fields(total="308.00", balance_due="308.00"), CFG) == []
    [issue] = check_balance_due(
        fields(total="308.00", amount_paid="100.00", balance_due="308.00"), CFG
    )
    assert (issue.rule_code, issue.field_key) == ("balance_due_mismatch", "balance_due")


# ------------------------------------------------------------------ parsing


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("2", "2.0000"), ("1.459", "1.4590"), ("1,200", "1200.0000"), (3, "3.0000")],
)
def test_quantities_keep_up_to_four_decimals(raw, expected) -> None:
    assert str(parsing.parse_quantity(raw)) == expected


def test_a_quantity_is_never_rounded() -> None:
    with pytest.raises(ParseError):
        parsing.parse_quantity("1.23456")


def test_item_lines_carry_quantity_and_unit_price() -> None:
    [line] = parsing.build_lines(
        DocType.RECEIPT,
        {
            "line_items": [
                {"description": "Paper", "quantity": "2", "unit_price": "8.50", "amount": "17.00"}
            ]
        },
    )
    assert (line.quantity, line.unit_price, line.amount) == (
        Decimal("2.0000"),
        Decimal("8.5000"),
        Decimal("17.00"),
    )
    assert line.problems == []


@pytest.mark.parametrize(
    ("typed", "stored"),
    [
        ("Supplier bill", "supplier_bill"),
        ("sales invoice", "sales_invoice"),
        ("bill", "supplier_bill"),
    ],
)
def test_direction_is_stored_as_one_of_two_values(typed, stored) -> None:
    assert parsing.parse_header("direction", typed, "CAD").normalized_value == stored


def test_an_unknown_direction_is_a_problem() -> None:
    assert parsing.parse_header("direction", "maybe", "CAD").problem


# ------------------------------------------------------------------ journal (6.3, 7.3)

NAMES = journal.accounts()


def postings(entry: journal.Entry) -> list[tuple[str, str, str]]:
    return [(p.account, str(p.debit or ""), str(p.credit or "")) for p in entry.postings]


def test_receipt_paid_by_card_is_the_specification_example() -> None:
    receipt = fields(
        vendor_name="Office Mart",
        subtotal="34.00",
        hst="3.40",
        total="37.40",
        payment_method="Debit card ****1234",
        account="Office Supplies",
    )
    entry = journal.receipt_entry(receipt, DocType.RECEIPT)
    assert entry is not None
    assert postings(entry) == [
        ("Office Supplies", "34.00", ""),
        ("Input Tax", "3.40", ""),
        ("Bank", "", "37.40"),
    ]
    assert entry.balanced(Decimal("0.01"))


@pytest.mark.parametrize(
    ("method", "account"),
    [
        ("CASH", "Cash"),
        ("VISA ****4242", "Credit Card"),
        ("Mastercard", "Credit Card"),
        ("Interac", "Bank"),
    ],
)
def test_the_payment_method_decides_the_credited_account(method, account) -> None:
    entry = journal.receipt_entry(fields(total="10.00", payment_method=method), DocType.RECEIPT)
    assert entry is not None
    assert entry.postings[-1].account == account


def test_a_tip_is_its_own_debit() -> None:
    entry = journal.receipt_entry(
        fields(subtotal="40.00", hst="5.20", tip="8.00", total="53.20", payment_method="cash"),
        DocType.RECEIPT,
    )
    assert entry is not None
    assert ("Meals and Entertainment", "8.00", "") in postings(entry)
    assert entry.balanced(Decimal("0.01"))


def test_supplier_bill_is_the_specification_example() -> None:
    bill = fields(
        vendor_name="Host Co",
        subtotal="290.00",
        discount="10.00",
        hst="28.00",
        total="308.00",
        account="Hosting / IT Expense",
        direction="supplier_bill",
    )
    entry = journal.receipt_entry(bill, DocType.INVOICE)
    assert entry is not None
    assert postings(entry) == [
        ("Hosting / IT Expense", "280.00", ""),
        ("Input Tax", "28.00", ""),
        ("Accounts Payable", "", "308.00"),
    ]


def test_the_company_name_in_the_seller_block_makes_a_sales_invoice() -> None:
    invoice = fields(
        vendor_name="Maple Works Inc.",
        buyer_name="Client X",
        subtotal="100.00",
        hst="13.00",
        total="113.00",
    )
    entry = journal.receipt_entry(invoice, DocType.INVOICE, company_name="Maple Works")
    assert entry is not None
    assert postings(entry) == [
        ("Accounts Receivable", "113.00", ""),
        ("Revenue", "", "100.00"),
        ("Output Tax", "", "13.00"),
    ]
    assert "seller block" in entry.note


def test_the_company_name_in_bill_to_makes_a_supplier_bill() -> None:
    invoice = fields(vendor_name="Paper Co", buyer_name="MAPLE WORKS LTD", total="50.00")
    assert journal.invoice_direction(invoice, "Maple Works Inc")[0] == "supplier_bill"


def test_without_the_company_name_a_supplier_bill_is_assumed_and_said() -> None:
    issues = journal.journal_issues(
        DocType.INVOICE, fields(vendor_name="Paper Co", total="50.00"), [], Decimal("0.01")
    )
    assert [issue.rule_code for issue in issues] == ["invoice_direction_assumed"]


def test_an_entry_that_does_not_balance_is_an_error() -> None:
    issues = journal.journal_issues(
        DocType.RECEIPT, fields(subtotal="34.00", hst="3.40", total="40.00"), [], Decimal("0.01")
    )
    [issue] = issues
    assert (issue.rule_code, issue.severity) == ("journal_unbalanced", "error")
    assert "debits 37.40, credits 40.00" in issue.message


def test_a_refund_turns_every_side_round() -> None:
    entry = journal.receipt_entry(
        fields(subtotal="-10.00", hst="-1.30", total="-11.30", payment_method="visa"),
        DocType.RECEIPT,
    )
    assert entry is not None
    assert postings(entry) == [
        ("Uncategorized Expense", "", "10.00"),
        ("Input Tax", "", "1.30"),
        ("Credit Card", "11.30", ""),
    ]


def test_bank_lines_are_posted_the_other_way_round() -> None:
    lines = [
        LineInput(1, description="Salary", credit=Decimal("3500.00")),
        LineInput(2, description="ATM", debit=Decimal("200.00")),
        LineInput(3, description="no amount"),
    ]
    entries = journal.statement_entries(DocType.BANK_STATEMENT, lines)
    assert [postings(entry) for entry in entries] == [
        [("Bank", "3500.00", ""), ("Uncategorized Income", "", "3500.00")],
        [("Uncategorized Expense", "200.00", ""), ("Bank", "", "200.00")],
    ]


def test_card_lines_follow_section_5_2() -> None:
    lines = [
        LineInput(1, description="Payment - thank you", credit=Decimal("1200.00")),
        LineInput(2, description="Office Mart - supplies", debit=Decimal("85.50")),
        LineInput(3, description="Office Mart - refund", credit=Decimal("20.00")),
        LineInput(4, description="Interest charge", debit=Decimal("12.00")),
        LineInput(5, description="Annual fee", debit=Decimal("99.00")),
    ]
    entries = journal.statement_entries(DocType.CREDIT_CARD_STATEMENT, lines)
    assert [postings(entry) for entry in entries] == [
        [("Credit Card", "1200.00", ""), ("Bank", "", "1200.00")],
        [("Uncategorized Expense", "85.50", ""), ("Credit Card", "", "85.50")],
        [("Credit Card", "20.00", ""), ("Uncategorized Expense", "", "20.00")],
        [("Interest Expense", "12.00", ""), ("Credit Card", "", "12.00")],
        [("Bank Charges", "99.00", ""), ("Credit Card", "", "99.00")],
    ]


# ------------------------------------------------------------------ document type


def test_a_type_the_operator_chose_is_certain() -> None:
    assert type_evidence.evidence("receipt", "", chosen_by_operator=True).confidence == 1.0


def test_words_that_agree_with_the_model_give_high_confidence() -> None:
    text = "Opening balance 5,000.00  Withdrawals  Deposits  Closing balance"
    found = type_evidence.evidence("bank_statement", text, chosen_by_operator=False)
    assert (found.confidence, found.words_suggest) == (0.9, "")


def test_words_that_point_elsewhere_are_reported() -> None:
    text = "INVOICE  Bill To: Client X  Terms: Net 30  Balance due"
    found = type_evidence.evidence("receipt", text, chosen_by_operator=False)
    assert (found.confidence, found.words_suggest) == (0.4, "invoice")


def test_no_text_means_the_type_cannot_be_checked() -> None:
    assert type_evidence.evidence("receipt", "", chosen_by_operator=False).confidence == 0.5


@pytest.mark.django_db
def test_new_optional_fields_are_not_missing_when_blank(user) -> None:
    from document_intake.services.extraction import run_extraction
    from document_intake.tests.factories import DocumentFactory
    from document_intake.tests.fakes import RECEIPT, FakeProvider
    from document_intake.tests.unit.test_sources import statement_pdf

    doc = DocumentFactory(uploaded_by=user, content=statement_pdf(), doc_type=DocType.RECEIPT)
    run_extraction(doc.id, FakeProvider(dict(RECEIPT)))
    status = {f.key: f.status for f in doc.latest_result().fields.all()}
    assert status["discount"] == status["tip"] == status["vendor_tax_id"] == "ok"
    assert status["gst"] == "missing"  # older fields as before
