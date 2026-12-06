"""Export of approved data.

Default CSV (unchanged), in QuickBooks-Desktop-friendly columns:
  Statements: one row per transaction  -> Date, Description, Debit, Credit, Balance
  Receipts / invoices: one row per doc -> Date, Vendor, Account, Description, Subtotal, Tax,
                                          Total, Currency
Other layouts (specification, section 10), chosen with ``layout``:
  records       one common record per journal line (CSV), the same for all four types
  records_json  the same records as JSON
  bank3         bank-feed CSV: Date, Description, Amount (money out negative)
  bank4         bank-feed CSV: Date, Description, Debit, Credit (as the review screen)
Lines an operator excluded (same-value decision) are left out of the default and bank-feed
files; in the common records they are listed with review_status "excluded_by_operator".
The target accounting system's exact import format must still be confirmed with its own
documentation.

Only approved (or already exported) documents can be exported.
"""

from __future__ import annotations

import csv
import io
import json
import uuid
from decimal import Decimal
from typing import Any

from django.db import transaction

from document_intake.conf import intake_settings
from document_intake.exceptions import InvalidTransition
from document_intake.extraction.schemas import SALES_INVOICE, family
from document_intake.models import AuditAction, DocType, Document, DocumentStatus, ExtractionResult
from document_intake.validators.common import money

from . import audit, journal, lifecycle, same_value

EXPORTABLE = (DocumentStatus.APPROVED, DocumentStatus.EXPORTED)
STATEMENT_COLUMNS = ["Date", "Description", "Debit", "Credit", "Balance"]
RECEIPT_COLUMNS = [
    "Date",
    "Vendor",
    "Account",
    "Description",
    "Subtotal",
    "Tax",
    "Total",
    "Currency",
]
_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def safe_text(value: str) -> str:
    """Neutralise spreadsheet formula injection in free-text cells."""
    return f"'{value}" if value.startswith(_FORMULA_PREFIXES) else value


def _money(value: Decimal | None) -> str:
    return "" if value is None else f"{value:.2f}"


def _statement_rows(result: ExtractionResult) -> list[list[str]]:
    return [
        [
            line.date.isoformat() if line.date else "",
            safe_text(line.description),
            _money(line.debit),
            _money(line.credit),
            _money(line.balance),
        ]
        for line in result.lines.filter(excluded_by_operator=False).order_by("line_no")
    ]


def _receipt_rows(result: ExtractionResult, currency_default: str) -> list[list[str]]:
    rows = list(result.fields.all())
    text = {f.key: f.value for f in rows}
    # Amounts and dates come from the normalised column only; an unreadable value that a
    # reviewer acknowledged exports as blank rather than as garbage.
    norm = {f.key: f.normalized_value for f in rows}
    taxes = [Decimal(norm[k]) for k in ("gst", "hst", "pst") if norm.get(k)]
    return [
        [
            norm.get("invoice_date", ""),
            safe_text(text.get("vendor_name", "")),
            safe_text(text.get("account", "")),
            safe_text(text.get("description", "")),
            norm.get("subtotal", ""),
            _money(sum(taxes, Decimal("0.00"))) if taxes else "",
            norm.get("total", ""),
            norm.get("currency", "") or currency_default,
        ]
    ]


LAYOUTS = ("default", "records", "records_json", "bank3", "bank4")
RECORD_COLUMNS = [
    "transaction_id",
    "entry_id",
    "document_type",
    "document_id",
    "page",
    "line",
    "date",
    "description",
    "debit",
    "credit",
    "account",
    "counterparty",
    "tax_amount",
    "tax_rate",
    "currency",
    "confidence",
    "review_status",
]
DOCUMENT_TYPES = {
    "bank_statement": "bank_statement",
    "credit_card_statement": "credit_card",
    "receipt": "receipt",
    "invoice": "invoice_bill",
}
# Fixed namespace: the same document, version, line and posting always get the same id.
_ID_NAMESPACE = uuid.UUID("6f1d2a8e-4f3b-5c1a-9d7e-2b8c0e4a7f15")


def confidence(status: str, edited: bool, method: str) -> float:
    """Extraction confidence 0-1 from the evidence the checks give, not a model probability:
    1.0 typed or confirmed by a person, 0.95 read from the PDF text and every check passes,
    0.9 read by OCR or the model and every check passes, 0.6 with a warning or a missing
    value, 0.3 with an error."""
    if edited:
        return 1.0
    if status == "error":
        return 0.3
    if status in ("warning", "missing"):
        return 0.6
    return 0.95 if method == "pdf_text" else 0.9


def _currency(result: ExtractionResult) -> str:
    field = result.fields.filter(key="currency").first()
    value = field.normalized_value if field is not None else ""
    return value or str(intake_settings.DEFAULT_CURRENCY)


def records(document: Document, result: ExtractionResult) -> list[dict[str, Any]]:
    """Common records (section 10): one per journal line, for every document type."""
    from .validation import field_input, line_input

    doc_type = document.effective_doc_type
    approved = document.status in EXPORTABLE
    rows = list(result.lines.order_by("line_no"))
    field_rows = list(result.fields.all())
    fields = {row.key: field_input(row) for row in field_rows}
    lines = [line_input(row, doc_type) for row in rows]
    entries = journal.entries_for(doc_type, fields, lines, company_name=document.company_name)
    by_no = {row.line_no: row for row in rows}
    currency = _currency(result)
    method = result.extraction_method
    out: list[dict[str, Any]] = []
    for entry in entries:
        row = by_no.get(entry.line_no) if entry.line_no is not None else None
        excluded = bool(row is not None and row.excluded_by_operator)
        if row is not None:
            score = confidence(row.status, row.edited_at is not None, method)
        else:
            figures = [f for f in field_rows if f.key in _RECEIPT_FIGURES and f.value.strip()]
            score = min(
                (confidence(f.status, f.edited_at is not None, method) for f in figures),
                default=0.3,
            )
        status = "excluded_by_operator" if excluded else "approved" if approved else "pending"
        entry_id = uuid.uuid5(_ID_NAMESPACE, f"{document.pk}:{result.version}:{entry.line_no}")
        # A receipt's vendor, or an invoice's vendor or customer; statements do not say.
        counterparty = "" if row is not None else entry.description
        taxes, base = _tax_figures(fields)
        for index, posting in enumerate(entry.postings):
            tax_posting = posting.account in (
                journal.accounts()["input_tax"],
                journal.accounts()["output_tax"],
            )
            out.append(
                {
                    "transaction_id": str(uuid.uuid5(_ID_NAMESPACE, f"{entry_id}:{index}")),
                    "entry_id": str(entry_id),
                    "document_type": DOCUMENT_TYPES.get(doc_type, doc_type),
                    "document_id": str(document.pk),
                    "page": row.page if row is not None and row.page else None,
                    "line": entry.line_no,
                    "date": entry.date.isoformat() if entry.date else "",
                    "description": entry.description,
                    "debit": _money(posting.debit),
                    "credit": _money(posting.credit),
                    "account": posting.account,
                    "counterparty": counterparty,
                    "tax_amount": _money(taxes) if tax_posting and taxes else "",
                    "tax_rate": f"{taxes / base:.4f}" if tax_posting and taxes and base else "",
                    "currency": currency,
                    "confidence": score,
                    "review_status": status,
                }
            )
    return out


_RECEIPT_FIGURES = ("subtotal", "discount", "gst", "hst", "pst", "tip", "shipping", "total")


def _tax_figures(fields: dict[str, Any]) -> tuple[Decimal, Decimal | None]:
    taxes = sum((money(fields, key) or Decimal("0") for key in ("gst", "hst", "pst")), Decimal(0))
    subtotal = money(fields, "subtotal")
    discount = abs(money(fields, "discount") or Decimal("0"))
    base = subtotal - discount if subtotal is not None else None
    return taxes, base if base else None


def _bank_feed(document: Document, result: ExtractionResult, columns: int) -> list[list[str]]:
    """Statement lines (or the receipt / invoice total) as a bank feed: money out is a
    negative amount (3 columns) or in the Debit column (4 columns)."""
    doc_type = document.effective_doc_type
    found: list[tuple[str, str, Decimal, Decimal]] = []  # date, description, out, in
    if family(doc_type) == "statement":
        for line in result.lines.filter(excluded_by_operator=False).order_by("line_no"):
            found.append(
                (
                    line.date.isoformat() if line.date else "",
                    line.description,
                    line.debit or Decimal("0"),
                    line.credit or Decimal("0"),
                )
            )
    else:
        from .validation import field_input

        fields = {row.key: field_input(row) for row in result.fields.all()}
        entry = journal.receipt_entry(fields, doc_type, company_name=document.company_name)
        total = fields["total"].parsed if "total" in fields else None
        if entry is not None and isinstance(total, Decimal):
            direction, _ = journal.invoice_direction(fields, document.company_name)
            sales = doc_type == DocType.INVOICE and direction == SALES_INVOICE
            out, into = (Decimal("0"), total) if sales else (total, Decimal("0"))
            if total < 0:
                out, into = -into, -out
            found.append(
                (entry.date.isoformat() if entry.date else "", entry.description, out, into)
            )
    if columns == 3:
        return [[day, safe_text(text), _money(into - out)] for day, text, out, into in found]
    return [
        [day, safe_text(text), _money(out) if out else "", _money(into) if into else ""]
        for day, text, out, into in found
    ]


def export_csv(document: Document, actor: Any, layout: str = "default") -> tuple[str, str]:
    """Return (filename, file text). The first export moves the document to ``exported``.
    ``layout``: one of LAYOUTS (the default CSV when not given)."""
    if layout not in LAYOUTS:
        raise InvalidTransition(f"Unknown export layout {layout!r}.")
    if document.status not in EXPORTABLE:
        raise InvalidTransition("Only approved documents can be exported.")
    result = document.latest_result()
    if result is None:  # pragma: no cover - approved always has a result
        raise InvalidTransition("There is no extraction result to export.")
    if same_value.open_decisions(document):  # pragma: no cover - approval already requires it
        raise InvalidTransition("A same-value question is still open.")

    statement = family(document.effective_doc_type) == "statement"
    suffix = "csv"
    if layout in ("records", "records_json"):
        found = records(document, result)
        count = len(found)
        if layout == "records_json":
            text = json.dumps({"records": found}, indent=2)
            suffix = "json"
        else:
            text = _csv(
                RECORD_COLUMNS, [[_cell(item[key]) for key in RECORD_COLUMNS] for item in found]
            )
    elif layout in ("bank3", "bank4"):
        rows = _bank_feed(document, result, 3 if layout == "bank3" else 4)
        columns = (
            ["Date", "Description", "Amount"]
            if layout == "bank3"
            else ["Date", "Description", "Debit", "Credit"]
        )
        text, count = _csv(columns, rows), len(rows)
    else:
        columns = STATEMENT_COLUMNS if statement else RECEIPT_COLUMNS
        rows = (
            _statement_rows(result)
            if statement
            else _receipt_rows(result, str(intake_settings.DEFAULT_CURRENCY))
        )
        text, count = _csv(columns, rows), len(rows)

    with transaction.atomic():
        if document.status == DocumentStatus.APPROVED:
            lifecycle.mark_exported(document, actor)
        audit.record(
            AuditAction.EXPORT,
            document,
            actor,
            format="csv" if layout == "default" else layout,
            rows=count,
            version=result.version,
        )
    stem = document.original_filename.rsplit(".", 1)[0] or "document"
    name = "" if layout == "default" else f"-{layout.replace('_json', '')}"
    return f"{stem}-v{result.version}{name}.{suffix}", text


def _csv(columns: list[str], rows: list[list[str]]) -> str:
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\r\n")
    writer.writerow(columns)
    writer.writerows(rows)
    return out.getvalue()


def _cell(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return safe_text(value)
    return str(value)
