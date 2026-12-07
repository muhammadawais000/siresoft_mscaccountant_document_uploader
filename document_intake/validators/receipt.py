"""Rules for receipts and supplier invoices."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from decimal import Decimal

from .common import ZERO, close, day, field_problems, fmt, future_date, line_problems, money
from .types import FieldInput, Issue, LineInput, RuleConfig, Sev

TAX_KEYS = ("gst", "hst", "pst")

REQUIRED_RECEIPT = {"vendor_name": Sev.ERROR, "invoice_date": Sev.ERROR, "total": Sev.ERROR}
REQUIRED_INVOICE = {**REQUIRED_RECEIPT, "invoice_number": Sev.WARNING}


def _taxes(fields: Mapping[str, FieldInput]) -> tuple[Decimal, bool]:
    """Sum of the taxes shown, and whether any tax value was present at all."""
    values = [money(fields, key) for key in TAX_KEYS]
    present = [v for v in values if v is not None]
    return sum(present, ZERO), bool(present)


# Below the subtotal (specification, section 9): subtotal - discount + tax + tip +
# shipping = total. A discount is printed as a negative or with a minus sign: its size counts.
EXTRA_CHARGES = (("tip", "tip"), ("shipping", "shipping"))


def check_totals(fields: Mapping[str, FieldInput], cfg: RuleConfig) -> list[Issue]:
    """subtotal - discount + taxes + tip + shipping == total."""
    subtotal, total = money(fields, "subtotal"), money(fields, "total")
    if subtotal is None or total is None:
        return []
    keys = (*TAX_KEYS, "discount", "tip", "shipping")
    if any(fields.get(k) is not None and fields[k].problem for k in keys):
        return []  # an unreadable value is already an error; the sum would be meaningless
    tax, _ = _taxes(fields)
    discount = money(fields, "discount")
    expected = subtotal + tax
    parts = [f"Subtotal {fmt(subtotal)}"]
    if discount:
        expected -= abs(discount)
        parts.append(f"- discount {fmt(abs(discount))}")
    parts.append(f"+ tax {fmt(tax)}")
    for key, label in EXTRA_CHARGES:
        value = money(fields, key)
        if value:
            expected += value
            parts.append(f"+ {label} {fmt(value)}")
    if close(expected, total, cfg.tolerance):
        return []
    return [
        Issue(
            "total_mismatch",
            Sev.ERROR,
            f"{' '.join(parts)} = {fmt(expected)}, "
            f"but total is {fmt(total)} (difference {fmt(total - expected)}).",
            "total",
        )
    ]


def check_total_from_lines(
    fields: Mapping[str, FieldInput], lines: Sequence[LineInput], cfg: RuleConfig
) -> list[Issue]:
    """Without a subtotal: line items - discount + taxes + tip + shipping == total. A
    warning: item lines are the least reliable part of a receipt's reading."""
    total, items = money(fields, "total"), line_total(lines)
    if money(fields, "subtotal") is not None or total is None or items is None:
        return []
    if fields.get("subtotal") is not None and fields["subtotal"].problem:
        return []
    keys = (*TAX_KEYS, "discount", "tip", "shipping")
    if any(fields.get(k) is not None and fields[k].problem for k in keys):
        return []
    tax, _ = _taxes(fields)
    expected = items + tax
    parts = [f"Line items {fmt(items)}"]
    discount = money(fields, "discount")
    if discount:
        expected -= abs(discount)
        parts.append(f"- discount {fmt(abs(discount))}")
    parts.append(f"+ tax {fmt(tax)}")
    for key, label in EXTRA_CHARGES:
        value = money(fields, key)
        if value:
            expected += value
            parts.append(f"+ {label} {fmt(value)}")
    if close(expected, total, cfg.tolerance):
        return []
    return [
        Issue(
            "total_from_lines_mismatch",
            Sev.WARNING,
            f"No subtotal: {' '.join(parts)} = {fmt(expected)}, but total is {fmt(total)} "
            f"(difference {fmt(total - expected)}). Check the line items and taxes.",
            "total",
        )
    ]


def check_line_arithmetic(lines: Sequence[LineInput], cfg: RuleConfig) -> list[Issue]:
    """Quantity x unit price = line total, for lines that show all three."""
    issues = []
    for line in lines:
        if line.quantity is None or line.unit_price is None or line.amount is None:
            continue
        expected = (line.quantity * line.unit_price).quantize(Decimal("0.01"))
        if close(expected, line.amount, cfg.tolerance):
            continue
        issues.append(
            Issue(
                "line_arithmetic_mismatch",
                Sev.WARNING,
                f"Quantity {line.quantity.normalize():f} x unit price "
                f"{line.unit_price.normalize():f} = {fmt(expected)}, but the line total is "
                f"{fmt(line.amount)}.",
                line_no=line.line_no,
            )
        )
    return issues


def check_balance_due(fields: Mapping[str, FieldInput], cfg: RuleConfig) -> list[Issue]:
    """Total - amount paid = balance due (partly paid invoices keep both)."""
    total, paid, due = (money(fields, key) for key in ("total", "amount_paid", "balance_due"))
    if total is None or due is None:
        return []
    expected = total - (paid or ZERO)
    if close(expected, due, cfg.tolerance):
        return []
    return [
        Issue(
            "balance_due_mismatch",
            Sev.WARNING,
            f"Total {fmt(total)} - amount paid {fmt(paid or ZERO)} = {fmt(expected)}, but "
            f"balance due is {fmt(due)} (difference {fmt(due - expected)}).",
            "balance_due",
        )
    ]


def check_line_sum(
    fields: Mapping[str, FieldInput], lines: Sequence[LineInput], cfg: RuleConfig
) -> list[Issue]:
    """Sum of line-item amounts == subtotal (only when every line amount is known)."""
    subtotal = money(fields, "subtotal")
    if subtotal is None or not lines:
        return []
    if any(line.amount is None for line in lines):
        return [
            Issue(
                "line_sum_unverified",
                Sev.WARNING,
                "Some line amounts are missing, so line items cannot be checked against "
                "the subtotal.",
                "subtotal",
            )
        ]
    line_total = sum((line.amount for line in lines if line.amount is not None), ZERO)
    if close(line_total, subtotal, cfg.tolerance):
        return []
    return [
        Issue(
            "line_sum_mismatch",
            Sev.ERROR,
            f"Line items add up to {fmt(line_total)}, but subtotal is {fmt(subtotal)} "
            f"(difference {fmt(subtotal - line_total)}).",
            "subtotal",
        )
    ]


def line_total(lines: Sequence[LineInput]) -> Decimal | None:
    """The sum of the item amounts, or None without lines or when any amount is missing."""
    if not lines or any(line.amount is None for line in lines):
        return None
    return sum((line.amount for line in lines if line.amount is not None), ZERO)


def check_tax_rate(
    fields: Mapping[str, FieldInput], cfg: RuleConfig, lines: Sequence[LineInput] = ()
) -> list[Issue]:
    """Warn when total tax is far from the expected rate (Ontario HST 13%). Warning only.
    Without a subtotal, the line items less any discount are the base."""
    subtotal = money(fields, "subtotal")
    base_name = "the subtotal"
    if subtotal is None:
        items = line_total(lines)
        if items is not None:
            subtotal = items - abs(money(fields, "discount") or ZERO)
            base_name = "the line items"
    tax, present = _taxes(fields)
    if subtotal is None or subtotal <= ZERO or not present or tax == ZERO:
        return []
    rate = tax / subtotal
    if abs(rate - cfg.expected_tax_rate) <= cfg.tax_rate_slack:
        return []
    return [
        Issue(
            "tax_rate_unusual",
            Sev.WARNING,
            f"Tax is {rate * 100:.1f}% of {base_name}; "
            f"{cfg.expected_tax_rate * 100:.0f}% was expected. Check the tax amounts.",
            "hst" if money(fields, "hst") is not None else "gst",
        )
    ]


def check_dates(fields: Mapping[str, FieldInput], cfg: RuleConfig) -> list[Issue]:
    invoice_date, due_date = day(fields, "invoice_date"), day(fields, "due_date")
    issues = future_date(invoice_date, "invoice_date", cfg.today)
    if invoice_date and due_date and due_date < invoice_date:
        issues.append(
            Issue("due_before_invoice", Sev.WARNING, "Due date is before invoice date.", "due_date")
        )
    return issues


def check_negative_total(fields: Mapping[str, FieldInput]) -> list[Issue]:
    total = money(fields, "total")
    if total is not None and total < ZERO:
        return [
            Issue(
                "negative_total",
                Sev.WARNING,
                "Total is negative. Confirm this is a refund or credit note.",
                "total",
            )
        ]
    return []


def validate_receipt(
    fields: Mapping[str, FieldInput],
    lines: Sequence[LineInput],
    cfg: RuleConfig,
    *,
    invoice: bool = False,
) -> list[Issue]:
    required = REQUIRED_INVOICE if invoice else REQUIRED_RECEIPT
    return [
        *field_problems(fields, required),
        *line_problems(lines),
        *check_totals(fields, cfg),
        *check_total_from_lines(fields, lines, cfg),
        *check_line_sum(fields, lines, cfg),
        *check_line_arithmetic(lines, cfg),
        *check_balance_due(fields, cfg),
        *check_tax_rate(fields, cfg, lines),
        *check_dates(fields, cfg),
        *check_negative_total(fields),
    ]
