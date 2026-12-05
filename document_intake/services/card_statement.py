"""The credit card report: debits, credits, totals, balance and checks for a stored result.

Built from the current lines and header fields, so it follows every reviewer edit.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel

from document_intake.conf import intake_settings
from document_intake.extraction import parsing
from document_intake.extraction import statement_processor as processor
from document_intake.models import (
    DocType,
    ExtractedField,
    ExtractedLine,
    ExtractionMethod,
    ExtractionResult,
)
from document_intake.validators import Issue
from document_intake.validators.types import Sev

ISSUE_CODES = {
    "closing_ok": ("balance_mismatch", "closing_balance"),
    "debits_ok": ("card_debits_mismatch", ""),
    "credits_ok": ("card_credits_mismatch", ""),
    "rows_ok": ("card_rows_mismatch", ""),
    "section_ok": ("card_section_mismatch", ""),
}


class CardReport(BaseModel):
    status: Literal["ok", "needs_review"]
    debits: list[processor.CardRow]
    credits: list[processor.CardRow]
    unclassified: list[processor.CardRow]
    totals: processor.Totals
    balance: processor.Balance
    checks: list[processor.Check]
    warnings: list[str]
    # Things done for the reviewer that need no action (not shown in the red banner).
    notes: list[str] = []
    unverified: list[tuple[str, str]] = []

    @property
    def receipts_attached(self) -> int:
        return sum(1 for row in self.debits if row.receipts)

    @property
    def has_tax(self) -> bool:
        return self.totals.total_tax is not None

    def as_dict(self) -> dict[str, Any]:
        """JSON-ready. Amounts are decimal strings; credits are shown as positive."""
        data = self.model_dump(mode="json", exclude={"unverified"})
        details = data.pop("checks")
        for row, source in zip(data["credits"], self.credits, strict=True):
            row["amount"] = str(abs(source.amount)) if source.amount is not None else None
        for row in data["debits"]:
            row["receipt_missing"] = not row["receipts"]
        return {
            **data,
            "checks": {check.code: check.ok for check in self.checks},
            "check_details": details,
        }


def is_card_result(result: ExtractionResult) -> bool:
    """Only results in the per-page format; older card results need a reprocess."""
    return (
        result.document.effective_doc_type == DocType.CREDIT_CARD_STATEMENT
        and "summary" in result.structured_data
    )


def _signed(line: ExtractedLine) -> Decimal | None:
    if line.debit is None and line.credit is None:
        return None
    return (line.debit or processor.ZERO) - (line.credit or processor.ZERO)


def _row(line: ExtractedLine) -> processor.CardRow:
    return processor.CardRow(
        id=str(line.pk),
        line_no=line.line_no,
        date=line.date,
        posting_date=line.posting_date,
        transaction_number=line.transaction_number,
        auth_number=line.auth_number,
        description=line.description,
        card_last4=line.card_last4,
        page=line.page,
        pre_tax=line.pre_tax,
        tax=line.tax,
        amount=_signed(line),
        receipts=[
            {"id": str(receipt.pk), "filename": receipt.original_filename}
            for receipt in line.receipts.all()
        ],
    )


def _header_amount(fields: Iterable[ExtractedField], key: str) -> Decimal | None:
    currency = str(intake_settings.DEFAULT_CURRENCY)
    for field in fields:
        if field.key == key:
            parsed = parsing.parse_header(key, field.value, currency).parsed
            return parsed if isinstance(parsed, Decimal) else None
    return None


_SUMMARY_AMOUNTS = (
    "payments",
    "payments_and_credits",
    "purchases_and_other_charges",
    "net_purchases",
    "cash_advances",
    "interest",
    "fees",
    "adjustments",
    "other_charges",
    "other_credits",
)


def _summary(
    raw: Mapping[str, Any], from_text: Iterable[str], warnings: list[str]
) -> dict[str, Decimal | None]:
    """Printed summary amounts. When the PDF's own summary could be read by its labels,
    only those are used: the model may put a number in the wrong box (seen: BMO's TOTAL
    CREDITS given as "payments and credits", a label BMO does not print)."""
    read = set(from_text) & set(_SUMMARY_AMOUNTS)
    values: dict[str, Decimal | None] = {}
    for key in _SUMMARY_AMOUNTS:
        if read and key not in read:
            values[key] = None
            continue
        try:
            values[key] = parsing.parse_printed_amount(raw.get(key))
        except parsing.ParseError:
            values[key] = None
            warnings.append(f"Printed {key.replace('_', ' ')} could not be read.")
    return values


_LABEL = {
    "payments": "payments",
    "payments_and_credits": "payments and credits",
    "other_credits": "other credits",
    "purchases_and_other_charges": "purchases",
    "net_purchases": "net purchases",
}
_CREDIT_SIDE = ("payments", "payments_and_credits", "other_credits")
_DEBIT_SIDE = ("purchases_and_other_charges", "net_purchases")


def _fit_model_summary(
    summary: dict[str, Decimal | None],
    rows: list[processor.CardRow],
    previous: Decimal | None,
    printed: Decimal | None,
    pages: list[str],
) -> tuple[dict[str, Decimal | None], set[str], list[str]]:
    """Summary totals only the model read (none could be read by label), checked by code.

    Seen on an RBC scan: the model gave the interest rate chart's balance (3,261.53) as
    purchases and the minimum payment (86.00) as payments. So:
    - an amount the text prints only in a rate chart is not a summary total;
    - when the transactions add up exactly from the previous to the new balance, they are
      the statement's payments and purchases, and a model total that differs is not used.
    Returns the summary, the keys not used, and a note for each.
    """
    summary = dict(summary)
    dropped: set[str] = set()
    notes: list[str] = []
    chart = processor.rate_chart_amounts(pages) if pages else set()
    for key, value in summary.items():
        if value is not None and abs(value) in chart:
            summary[key] = None
            dropped.add(key)
            notes.append(
                f"{abs(value):,.2f} is a balance in the interest rate chart, not the statement's "
                f"{key.replace('_', ' ')}; it was not used. No action needed."
            )
    totals = processor.compute_totals(rows)
    _, _, unclassified = processor.split_rows(rows)
    proven = (
        previous is not None
        and printed is not None
        and not unclassified
        and all(row.amount is not None for row in rows)
        and abs(processor.calculated_closing(previous, totals) - printed) < processor.CENT
    )
    if not proven:
        return summary, dropped, notes
    sides = (
        (_CREDIT_SIDE, processor.expected_credits(summary), totals.total_credits, "payments"),
        (_DEBIT_SIDE, processor.expected_debits(summary), totals.total_debits, "purchases"),
    )
    for keys, expected, actual, side in sides:
        if expected is None or abs(expected - actual) < processor.CENT:
            continue
        shown = ", ".join(
            f"{_LABEL[k]} {abs(v):,.2f}" for k in keys if (v := summary.get(k)) is not None
        )
        for key in keys:
            if summary.get(key) is not None:
                summary[key] = None
                dropped.add(key)
        notes.append(
            f"The model read the {side} total as {shown}, but the transactions add up "
            "exactly from the previous to the new balance, so they decide: "
            f"{actual:,.2f}. No action needed."
        )
    return summary, dropped, notes


def build_report(
    result: ExtractionResult,
    fields: Iterable[ExtractedField],
    lines: Iterable[ExtractedLine],
) -> CardReport | None:
    """None for anything that is not a card statement in the per-page format."""
    if not is_card_result(result):
        return None
    data = result.structured_data
    warnings: list[str] = []
    rows = [_row(line) for line in lines]
    fields = list(fields)
    previous = _header_amount(fields, "opening_balance")
    printed = _header_amount(fields, "closing_balance")
    pages = processor.split_pages(result.raw_text)
    from_text = data.get("summary_from_text") or []
    summary = _summary(data["summary"] or {}, from_text, warnings)
    dropped: set[str] = set()
    fitted: list[str] = []
    if not set(from_text) & set(_SUMMARY_AMOUNTS):  # every total is the model's reading
        summary, dropped, fitted = _fit_model_summary(summary, rows, previous, printed, pages)
    checks = processor.run_checks(
        rows,
        previous=previous,
        printed_closing=printed,
        summary=summary,
        sections=data.get("section_totals") or [],
        text_rows=processor.count_rows(pages),
        rows_from_ocr=result.extraction_method == ExtractionMethod.VISION_OCR,
    )
    debits, credits, unclassified = processor.split_rows(rows)
    totals = processor.compute_totals(rows)
    warnings += [
        f"Removed a line that is not a transaction: {row.get('description') or ''}".strip()
        for row in data.get("removed_rows") or []
    ]
    corrected = sum(1 for row in data.get("transactions") or [] if row.get("sign_corrected"))
    notes: list[str] = list(fitted)
    if data.get("rows_from_text"):
        notes.append("Transactions were read straight from the PDF text, not by the model.")
    if result.extraction_method == ExtractionMethod.VISION_OCR:
        notes.append(
            "Scan or photo: the model's numbers were checked against text read with OCR. "
            "Where OCR and the model disagree, the statement needs review."
        )
    if data.get("balances_rechecked"):
        notes.append(
            "The previous and new balance were read again and checked against the "
            "transactions. No action needed."
        )
    section = sum(1 for row in data.get("transactions") or [] if row.get("payment_section"))
    if section:
        notes.append(
            f"{section} payment{'s' if section != 1 else ''} printed without a minus under the "
            "statement's payments heading; taken as credit. No action needed."
        )
    ocr = result.extraction_method == ExtractionMethod.VISION_OCR
    if corrected and ocr:
        # Two fallible readers disagree on the sign: OCR's is used, a person must look.
        warnings.append(
            f"OCR and the model disagree on the sign of {corrected} "
            f"row{'s' if corrected != 1 else ''}; OCR's sign was used. Check them on the image."
        )
    if corrected and not ocr:
        notes.append(
            f"The model got the sign wrong on {corrected} row{'s' if corrected != 1 else ''}; "
            "the sign printed in the PDF was used. No action needed."
        )
    conflicts = [row for row in debits if row.amount and parsing.looks_like_credit(row.description)]
    warnings += [
        f"Line {row.line_no} reads like a payment or refund, but the printed amount is a charge."
        for row in conflicts
    ]
    source = "in the scan's OCR text" if ocr else "anywhere in the PDF"
    unverified = [
        (key, f"{label} {value} is not printed {source}; check it on the statement.")
        for key, label, value in _not_in_text(fields, _model_summary(data), pages)
        if key not in dropped
    ]
    warnings += [message for _, message in unverified]
    # Every amount must also be in the document's own text (PDF text or OCR): a second,
    # independent reading. Checked live, so a reviewer's correction clears it.
    in_text = processor.printed_amounts(pages) if pages else set()
    unseen = [row for row in rows if in_text and row.amount and abs(row.amount) not in in_text]
    warnings += [
        f"Line {row.line_no}: {abs(row.amount):,.2f} is not in the document text; "
        "check it against the document."
        for row in unseen
        if row.amount is not None
    ]
    warnings += [check.message for check in checks if check.failed]
    closing = None
    if previous is not None and not unclassified:  # never a balance with amounts left out
        closing = processor.calculated_closing(previous, totals)
    return CardReport(
        status=(
            "needs_review"
            if conflicts
            or unverified
            or unseen
            or (corrected and ocr)
            or any(c.failed for c in checks)
            else "ok"
        ),
        debits=debits,
        credits=credits,
        unclassified=unclassified,
        totals=totals,
        balance=processor.Balance(
            previous=previous,
            total_credits=totals.total_credits,
            total_debits=totals.total_debits,
            calculated_closing=closing,
            printed_closing=printed,
        ),
        checks=checks,
        warnings=warnings,
        notes=notes,
        unverified=unverified,
    )


def _model_summary(data: Mapping[str, Any]) -> Mapping[str, Any]:
    """Summary values the "not in the PDF" check should look at (the ones in use)."""
    read = set(data.get("summary_from_text") or []) & set(_SUMMARY_AMOUNTS)
    summary = data.get("summary") or {}
    return {k: v for k, v in summary.items() if not read or k in read}


_LABELS = {
    "opening_balance": "Opening balance",
    "closing_balance": "Closing balance",
    "payments": "Printed payments",
    "payments_and_credits": "Printed payments and credits",
    "purchases_and_other_charges": "Printed purchases",
    "net_purchases": "Printed net purchases",
    "cash_advances": "Printed cash advance",
    "interest": "Printed interest",
    "fees": "Printed fees",
    "adjustments": "Printed adjustments",
    "other_charges": "Printed other charges",
    "other_credits": "Printed other credits",
}


def _not_in_text(
    fields: Iterable[ExtractedField], summary: Mapping[str, Any], pages: list[str]
) -> list[tuple[str, str, str]]:
    """(field key, label, value) for amounts the model gave that the PDF does not print.

    The header balances are read as they stand now, so a reviewer's correction clears it.
    Scans have no text and are not checked here.
    """
    if not pages:
        return []
    printed = processor.printed_amounts(pages)
    values: list[tuple[str, Any]] = [
        (key, _header_amount(fields, key)) for key in ("opening_balance", "closing_balance")
    ]
    for key in _SUMMARY_AMOUNTS:
        try:
            values.append((key, parsing.parse_printed_amount(summary.get(key))))
        except parsing.ParseError:
            continue
    return [
        (
            key if key in ("opening_balance", "closing_balance") else "",
            _LABELS[key],
            f"{value:,.2f}",
        )
        for key, value in values
        if value is not None and value != 0 and abs(value) not in printed
    ]


def report_issues(report: CardReport, removed: Iterable[Mapping[str, Any]]) -> list[Issue]:
    """Failed checks block approval until acknowledged; unverifiable ones are warnings."""
    issues = []
    for check in report.checks:
        if not check.failed:
            continue
        code, key = ISSUE_CODES[check.code]
        if check.ok is None:
            code = code.replace("_mismatch", "_unverified")
        severity = Sev.ERROR if check.ok is False else Sev.WARNING
        issues.append(Issue(code, severity, check.message, key))
    issues += [
        Issue("card_value_not_in_text", Sev.WARNING, message, key)
        for key, message in report.unverified
    ]
    issues += [
        Issue(
            "card_row_removed",
            Sev.WARNING,
            f"Removed a line that is not a transaction: {row.get('description') or ''}".strip(),
        )
        for row in removed
    ]
    return issues
