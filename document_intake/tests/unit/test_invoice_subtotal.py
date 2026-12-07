"""A subtotal the model gave that the invoice does not print (it copied the total).

The layout is that of a real franchise fee invoice (items, HST, total, no subtotal line);
names and figures are invented.
"""

from __future__ import annotations

import io
from datetime import date
from decimal import Decimal
from typing import Any

import pytest
from reportlab.lib.pagesizes import letter
from reportlab.pdfgen import canvas

from document_intake.extraction import invoice_text, parsing
from document_intake.models import DocType
from document_intake.validators import LineInput, RuleConfig
from document_intake.validators.receipt import check_tax_rate, check_total_from_lines

CFG = RuleConfig(today=date(2026, 12, 7), expected_tax_rate=Decimal("0.13"))

# Items 1,000.00 + 500.00 + 240.00 = 1,740.00; HST 13% = 226.20; total 1,966.20.
TEXT = """Maple Franchise Co. Invoice
Date Invoice #
2026-11-05 F10021
Invoice To
Store 12 Maple Grill
Item Description Quantity U/M Price Each Amount
Fees Franchise fees - sales for October 2026 20,000.00 0.05 1,000.00
App - Fees Franchise fees on app sales for October 10,000.00 0.05 500.00
Delivery - Fees Franchise fees on delivery sales 4,800.00 0.05 240.00
Sales Tax Summary
HST (ON)@13.0% 226.20
Total Tax 226.20
Payments/Credits $0.00
Total
Phone # 905-555-0100 $1,966.20
Balance Due $1,966.20
"""


def invoice(**changes: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "vendor_name": "Maple Franchise Co.",
        "buyer_name": "Store 12 Maple Grill",
        "invoice_number": "F10021",
        "invoice_date": "2026-11-05",
        "subtotal": "1966.20",  # the model copied the total
        "hst": "226.20",
        "total": "1966.20",
        "balance_due": "1966.20",
        "line_items": [
            {"description": "Franchise fees", "quantity": "20000", "unit_price": "0.05",
             "amount": "1000.00"},
            {"description": "App fees", "quantity": "10000", "unit_price": "0.05",
             "amount": "500.00"},
            {"description": "Delivery fees", "quantity": "4800", "unit_price": "0.05",
             "amount": "240.00"},
        ],
    }  # fmt: skip
    data.update(changes)
    return data


# ------------------------------------------------------------------ the extraction check


def test_a_subtotal_the_pdf_does_not_print_is_set_aside() -> None:
    data = invoice()
    assert invoice_text.check_subtotal(data, TEXT, digital=True) == "not_printed"
    assert data["subtotal"] is None
    assert data["subtotal_check"] == {
        "reason": "not_printed",
        "model_subtotal": "1966.20",
        "line_total": "1740.00",
    }


def test_a_printed_subtotal_is_kept_even_when_it_does_not_fit() -> None:
    text = TEXT.replace("Sales Tax Summary", "Subtotal 1,740.00\nSales Tax Summary")
    data = invoice(subtotal="1700.00")  # misread: the total check reports it, as before
    assert invoice_text.check_subtotal(data, text, digital=True) is None
    assert data["subtotal"] == "1700.00"
    assert "subtotal_check" not in data


def test_a_copy_of_the_total_is_set_aside_even_when_a_subtotal_is_printed() -> None:
    text = TEXT.replace("Sales Tax Summary", "Subtotal 1,740.00\nSales Tax Summary")
    data = invoice()
    assert invoice_text.check_subtotal(data, text, digital=True) == "copy_of_total"
    assert data["subtotal"] is None


def test_a_subtotal_that_fits_is_kept_whatever_its_label() -> None:
    data = invoice(subtotal="1740.00")
    assert invoice_text.check_subtotal(data, TEXT, digital=True) is None
    assert data["subtotal"] == "1740.00"


def test_a_receipt_without_tax_keeps_a_subtotal_equal_to_its_total() -> None:
    data = invoice(subtotal="1740.00", hst=None, total="1740.00")
    text = "Coffee 1,740.00\nTotal 1,740.00"
    assert invoice_text.check_subtotal(data, text, digital=True) is None
    assert data["subtotal"] == "1740.00"


def test_on_a_scan_a_copy_of_the_total_is_found_by_the_figures() -> None:
    # OCR can miss a word, so a missing label alone is not enough on a scan.
    data = invoice()
    assert invoice_text.check_subtotal(data, TEXT, digital=False) == "copy_of_total"
    assert data["subtotal"] is None


def test_on_a_scan_a_subtotal_is_kept_when_the_lines_do_not_explain_the_total() -> None:
    lines = invoice()["line_items"][:2]  # a line was missed
    data = invoice(line_items=lines)
    assert invoice_text.check_subtotal(data, TEXT, digital=False) is None
    assert data["subtotal"] == "1966.20"


@pytest.mark.parametrize(
    "label",
    ["Subtotal", "SUB-TOTAL", "Sub Total", "Amount before tax", "Total before HST", "Net amount"],
)
def test_subtotal_labels(label) -> None:
    assert invoice_text.subtotal_printed(f"{label} 1,740.00")


def test_an_unreadable_figure_changes_nothing() -> None:
    data = invoice(hst="about 226")
    assert invoice_text.check_subtotal(data, TEXT, digital=True) is None
    assert data["subtotal"] == "1966.20"


# ------------------------------------------------------------------ checks without a subtotal


def fields(**values: str | None):
    return {
        key: parsing.parse_header(key, value, "CAD").as_input(key) for key, value in values.items()
    }


LINES = [LineInput(1, amount=Decimal("1000.00")), LineInput(2, amount=Decimal("500.00")),
         LineInput(3, amount=Decimal("240.00"))]  # fmt: skip


def test_lines_plus_tax_give_the_total() -> None:
    ok = fields(subtotal=None, hst="226.20", total="1966.20")
    assert check_total_from_lines(ok, LINES, CFG) == []
    [issue] = check_total_from_lines(fields(hst="226.20", total="2000.00"), LINES, CFG)
    assert (issue.rule_code, issue.severity) == ("total_from_lines_mismatch", "warning")
    assert issue.message.startswith("No subtotal: Line items 1,740.00 + tax 226.20 = 1,966.20")


def test_with_a_subtotal_the_lines_are_not_checked_against_the_total() -> None:
    assert check_total_from_lines(fields(subtotal="1.00", total="9.00"), LINES, CFG) == []


def test_the_tax_rate_uses_the_line_items_without_a_subtotal() -> None:
    assert check_tax_rate(fields(hst="226.20", total="1966.20"), CFG, LINES) == []
    [issue] = check_tax_rate(fields(hst="100.00", total="1840.00"), CFG, LINES)
    assert "of the line items" in issue.message


# ------------------------------------------------------------------ end to end


def invoice_pdf(text: str = TEXT) -> bytes:
    out = io.BytesIO()
    pdf = canvas.Canvas(out, pagesize=letter)
    for i, line in enumerate(text.splitlines()):
        pdf.drawString(40, 750 - 16 * i, line)
    pdf.showPage()
    pdf.save()
    return out.getvalue()


@pytest.mark.django_db
def test_the_invoice_has_no_errors_and_its_journal_balances(user) -> None:
    from document_intake.services.extraction import run_extraction
    from document_intake.tests.factories import DocumentFactory
    from document_intake.tests.fakes import FakeProvider

    doc = DocumentFactory(uploaded_by=user, content=invoice_pdf(), doc_type=DocType.INVOICE)
    result = run_extraction(doc.id, FakeProvider(invoice()))
    assert result is not None
    by_key = {f.key: f for f in result.fields.all()}
    assert by_key["subtotal"].value == ""
    assert by_key["subtotal"].status == "ok"
    issues = {i.rule_code: i for i in result.issues.all()}
    assert not [i for i in issues.values() if i.severity == "error"]
    assert "tax_rate_unusual" not in issues
    assert "journal_unbalanced" not in issues
    note = issues["subtotal_not_printed"]
    assert note.severity == "info"
    assert "subtotal of 1,966.20" in note.message
    assert "line items (1,740.00)" in note.message
    assert result.structured_data["subtotal_check"]["model_subtotal"] == "1966.20"


@pytest.mark.django_db
def test_a_subtotal_typed_by_the_reviewer_replaces_the_note(user) -> None:
    from document_intake.services import validation
    from document_intake.services.extraction import run_extraction
    from document_intake.tests.factories import DocumentFactory
    from document_intake.tests.fakes import FakeProvider

    doc = DocumentFactory(uploaded_by=user, content=invoice_pdf(), doc_type=DocType.INVOICE)
    result = run_extraction(doc.id, FakeProvider(invoice()))
    assert result is not None
    result.fields.filter(key="subtotal").update(value="1740.00")
    codes = {i.rule_code for i in validation.validate_result(result)}
    assert "subtotal_not_printed" not in codes
    assert not codes & {"total_mismatch", "line_sum_mismatch", "journal_unbalanced"}


@pytest.mark.django_db
def test_a_receipt_with_its_subtotal_is_unchanged(user) -> None:
    from document_intake.services.extraction import run_extraction
    from document_intake.tests.factories import DocumentFactory
    from document_intake.tests.fakes import RECEIPT, FakeProvider

    text = "Hardware Store\nScrews 50.00\nDrill bit 50.00\nSubtotal 100.00\nHST 13.00\nTotal 113.00"
    doc = DocumentFactory(uploaded_by=user, content=invoice_pdf(text), doc_type=DocType.RECEIPT)
    result = run_extraction(doc.id, FakeProvider(dict(RECEIPT)))
    assert result is not None
    assert result.fields.get(key="subtotal").value == "100.00"
    assert "subtotal_check" not in result.structured_data
