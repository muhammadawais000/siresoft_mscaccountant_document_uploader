"""Several invoices or receipts scanned into one PDF: which pages belong together.

Seen at a client: four supplier invoices, one per page, scanned into one file. Read as one
document, the model returns one invoice number and one total for all four.

Pages are grouped from their own text (the PDF text layer, else OCR), without the model:

* A document is finished on a page that prints a total with its amount ("Total $829.50",
  "Balance Due", "Amount Due"; a "Total" column heading with no amount is not one).
* The next page starts a new document when it has an invoice or receipt heading of its own,
  is not marked as a later page ("Page 2 of 3", "continued"), and does not repeat the
  invoice number of the page before it.
* Any other page belongs to the document before it (a second page of items, terms printed
  on the back), and so does a part that prints no total at all.

A file is split only when this finds at least two documents; otherwise it is read as
before. Pure functions: no database.
"""

from __future__ import annotations

import re
from collections.abc import Sequence

_AMOUNT = re.compile(r"\d[\d,]*[.,]\d{2}(?!\d)")
_TOTAL = re.compile(r"(?i)\b(grand\s+total|total|balance\s+due|amount\s+due)\b")
_HEADING = re.compile(r"(?i)\b(invoice|receipt|bill\s+to|sold\s+to)\b")
_LATER_PAGE = re.compile(r"(?i)\bpage\s*([2-9]|\d{2,})\s*(of|/)\s*\d+|\bcontinued\b|\bcont'?d\b")
_NUMBER_LABEL = re.compile(r"(?i)\b(invoice|receipt|inv)\s*(#|no\.?|number|num\.?)\s*:?")
# An invoice number: at least five characters, with digits, not a date, phone or amount.
_NUMBER = re.compile(r"[A-Z]{0,4}-?\d[\dA-Z-]{3,}")
_DATE_LIKE = re.compile(r"^\d{4}-\d{2}-\d{2}$|^\d{2}-\d{2}-\d{4}$")


def _lines(text: str) -> list[str]:
    return [line.strip() for line in text.splitlines() if line.strip()]


def has_total(text: str) -> bool:
    """A total with its amount: on the label's line, or on the next line when the label
    stands alone (a boxed "Total" with the amount printed under or beside it)."""
    lines = _lines(text)
    for i, line in enumerate(lines):
        match = _TOTAL.search(line)
        if match is None:
            continue
        if _AMOUNT.search(line[match.end() :]):
            return True
        alone = not re.sub(r"[^A-Za-z]", "", line[: match.start()] + line[match.end() :])
        if alone and i + 1 < len(lines) and _AMOUNT.search(lines[i + 1]):
            return True
    return False


def starts_document(text: str) -> bool:
    return _HEADING.search(text) is not None and _LATER_PAGE.search(text) is None


def _candidates(text: str) -> list[str]:
    found = []
    for token in re.split(r"[\s|]+", text):
        token = token.strip(".,:;()")
        if _NUMBER.fullmatch(token) and not _DATE_LIKE.match(token):
            found.append(token)
    return found


def invoice_number(text: str) -> str:
    """The number printed with an "Invoice #" label, on its line or the next; "" when not
    found. Used only to keep two pages of the same invoice together."""
    lines = _lines(text)
    for i, line in enumerate(lines):
        match = _NUMBER_LABEL.search(line)
        if match is None:
            continue
        same_line = _candidates(line[match.end() :])
        if same_line:
            return same_line[0]
        if i + 1 < len(lines):
            below = _candidates(lines[i + 1])
            if below:
                return below[-1]
    return ""


def page_groups(pages: Sequence[str]) -> list[list[int]]:
    """Page numbers (from 1) of each document in the file, in order."""
    groups: list[list[int]] = []
    finished = False
    previous_number = ""
    for index, text in enumerate(pages):
        own_number = invoice_number(text)
        same_invoice = bool(own_number) and own_number == previous_number
        # A heading page with no total, followed by another document's first page, is a
        # back page of the one before (terms that mention "invoice"), not a document.
        following = pages[index + 1] if index + 1 < len(pages) else ""
        next_starts = starts_document(following) and not (
            own_number and invoice_number(following) == own_number
        )
        new = not groups or (
            finished
            and starts_document(text)
            and not same_invoice
            and (has_total(text) or not next_starts)
        )
        if new:
            groups.append([index + 1])
            finished = has_total(text)
        else:
            groups[-1].append(index + 1)
            finished = finished or has_total(text)
        previous_number = own_number or previous_number
    # A part without any total of its own (terms printed on the back that mention the
    # invoice, a cover page) belongs to the document before it.
    merged: list[list[int]] = []
    for group in groups:
        if merged and not any(has_total(pages[number - 1]) for number in group):
            merged[-1].extend(group)
        else:
            merged.append(group)
    return merged


def pages_label(pages: Sequence[int]) -> str:
    if len(pages) == 1:
        return f"page {pages[0]}"
    return f"pages {pages[0]}-{pages[-1]}"
