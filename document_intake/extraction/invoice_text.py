"""A subtotal the model gave that the document does not print.

Seen with qwen2.5:7b on a digital invoice with no subtotal line (items, HST and total
only): the model copied the total into ``subtotal``. Every total, tax-rate and journal check
then failed, though the document's own figures add up.

The model's subtotal is set aside (kept in ``subtotal_check`` for the reviewer and the audit)
only when it does not fit the other figures, and either

* the PDF's own text prints no subtotal label (digital PDFs only: OCR can miss a word), or
* it is the total itself, there is tax, and the line items plus tax give the total.

A subtotal that fits (subtotal - discount + tax + tip + shipping = total) is always kept, so
a real subtotal printed under an unusual label is never lost. Pure functions: no database.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from decimal import Decimal
from typing import Any

from .parsing import ParseError, parse_money

SUBTOTAL_LABEL = re.compile(
    r"(?i)\b(sub[\s-]?total|sous[\s-]?total|(amount|total|sales?)\s+(before|excl\.?|excluding|"
    r"pre)[\s-]?(tax|taxes|hst|gst)|pre[\s-]?tax\s+(total|amount)|net\s+(amount|total)|"
    r"taxable\s+amount|montant\s+avant\s+taxes)\b"
)
TAX_KEYS = ("gst", "hst", "pst")
NOT_PRINTED = "not_printed"
COPY_OF_TOTAL = "copy_of_total"
ZERO = Decimal("0.00")
CENT = Decimal("0.01")


def subtotal_printed(text: str) -> bool:
    return SUBTOTAL_LABEL.search(text) is not None


def _amount(data: Mapping[str, Any], key: str) -> Decimal | None:
    try:
        return parse_money(data.get(key))
    except ParseError:
        raise _Unreadable from None


class _Unreadable(Exception):
    """A figure the model gave cannot be read: the checks report it, nothing is changed."""


def _line_total(data: Mapping[str, Any]) -> Decimal | None:
    """The sum of the item amounts, or None when any is missing or unreadable."""
    items = data.get("line_items") or []
    if not isinstance(items, list) or not items:
        return None
    amounts = []
    for item in items:
        if not isinstance(item, dict):
            return None
        value = _amount(item, "amount")
        if value is None:
            return None
        amounts.append(value)
    return sum(amounts, ZERO)


def check_subtotal(data: dict[str, Any], text: str, *, digital: bool) -> str | None:
    """Clear ``data["subtotal"]`` when it is not the document's (see the module notes).

    Returns why (``not_printed`` or ``copy_of_total``), or None when nothing changed. What
    the model said is kept in ``data["subtotal_check"]``.
    """
    try:
        subtotal, total = _amount(data, "subtotal"), _amount(data, "total")
        if subtotal is None or total is None:
            return None
        taxes = sum((_amount(data, key) or ZERO for key in TAX_KEYS), ZERO)
        extras = sum((_amount(data, key) or ZERO for key in ("tip", "shipping")), ZERO)
        discount = abs(_amount(data, "discount") or ZERO)
        lines = _line_total(data)
    except _Unreadable:
        return None
    if abs(subtotal - discount + taxes + extras - total) <= CENT:
        return None  # it fits the other figures: keep it, whatever its label
    reason = None
    if digital and text.strip() and not subtotal_printed(text):
        reason = NOT_PRINTED
    elif (
        subtotal == total
        and taxes > ZERO
        and lines is not None
        and abs(lines - discount + taxes + extras - total) <= CENT
    ):
        reason = COPY_OF_TOTAL
    if reason is None:
        return None
    data["subtotal_check"] = {
        "reason": reason,
        "model_subtotal": str(subtotal),
        "line_total": None if lines is None else str(lines),
    }
    data["subtotal"] = None
    return reason
