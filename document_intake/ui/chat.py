"""What the chat page shows under an answer: the figures the tools looked up.

The model's sentence is what it wrote; these rows are what the database said, so a reader
can check one against the other.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

TOOL_TITLES = {
    "list_documents": "Documents found",
    "document_facts": "Document facts",
    "find_transactions": "Transactions found",
}
LABELS = {
    "file": "File",
    "type": "Type",
    "review_status": "Review status",
    "uploaded": "Uploaded",
    "institution": "Institution",
    "period_start": "Period start",
    "period_end": "Period end",
    "transactions": "Transactions",
    "count": "Count",
    "debit_count": "Debits (count)",
    "total_debits": "Total debits",
    "credit_count": "Credits (count)",
    "total_credits": "Total credits",
    "available_credit_calculated": "Available credit (calculated)",
    "open_review_issues": "Open review issues",
    "note": "Note",
    "error": "Error",
    "opening_balance": "Opening balance",
    "closing_balance": "Closing balance",
    "credit_limit": "Credit limit",
    "available_credit": "Available credit",
    "statement_date": "Statement date",
    "payment_due_date": "Payment due date",
    "account_last4": "Account (last 4)",
    "currency": "Currency",
    "statement_period_start": "Period start",
    "statement_period_end": "Period end",
    "vendor_name": "Vendor",
    "invoice_number": "Invoice #",
    "invoice_date": "Invoice date",
    "subtotal": "Subtotal",
    "gst": "GST",
    "hst": "HST",
    "pst": "PST",
    "total": "Total",
}
HIDDEN = {"id", "available_credit_note", "shown"}


def _label(key: str) -> str:
    return LABELS.get(key, key.replace("_", " ").capitalize())


def source_view(source: Mapping[str, Any]) -> dict[str, Any]:
    """One looked-up result as a title, label/value rows and (for lists) a small table."""
    result = source.get("result")
    rows: list[tuple[str, str]] = []
    table: list[Mapping[str, Any]] = []
    if isinstance(result, Mapping):
        for key, value in result.items():
            if key in HIDDEN or value in (None, ""):
                continue
            if key == "values" and isinstance(value, Mapping):
                rows += [(_label(k), str(v)) for k, v in value.items() if k not in result]
            elif isinstance(value, list):
                table = [item for item in value if isinstance(item, Mapping)]
            elif not isinstance(value, Mapping):
                rows.append((_label(key), str(value)))
    columns = [key for key in (table[0].keys() if table else []) if key not in HIDDEN]
    return {
        "title": TOOL_TITLES.get(str(source.get("tool")), str(source.get("tool"))),
        "rows": rows,
        "columns": [_label(key) for key in columns],
        "table": [[item.get(key) for key in columns] for item in table],
    }
