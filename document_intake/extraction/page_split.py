"""Several invoices or receipts scanned into one PDF: which pages belong together.

Seen at a client: four supplier invoices, one per page, scanned into one file. Read as one
document, the model returns one invoice number and one total for all four.

Pages are grouped from their own text (the PDF text layer, else OCR), without the model:

* A document is finished on a page that prints a total with its amount ("Total $829.50",
  "Balance Due", "Amount Due"; a "Total" column heading with no amount is not one), on a
  page with the words of a totals block ("Balance Due", "Total Tax", "Grand Total"), even
  when OCR could not read the amounts, or on its last page by its own count ("Page 2 of
  2", "Page 1 of 1").
* The next page starts a new document when it is a first page by its own count ("Page 1
  of 2"), or when it has an invoice or receipt heading of its own and is not marked as a
  later page ("Page 2 of 3", "continued"); either way it must not repeat the invoice number
  of the page before it. A heading page with an invoice number other than the one before
  it always starts a new document, even when OCR could not read the totals. So does a page
  with an invoice's header block: "Bill To" (or "Sold To", "Invoice To") with an "Invoice
  #" or "Invoice Date" label. Those labels are printed large and rarely under a pen mark,
  so they are read when the number and the total are not.
* Any other page belongs to the document before it (a second page of items, terms printed
  on the back), and so does a part with neither a total nor an invoice heading (a
  back-order list printed "Page 1 of 1").

A file is split only when this finds at least two documents; otherwise it is read as
before. Pure functions: no database.
"""

from __future__ import annotations

import re
from collections.abc import Sequence

_AMOUNT = re.compile(r"\d[\d,]*[.,]\d{2}(?!\d)")
_AMOUNT_ALONE = re.compile(r"(?i)^\s*(?:CAD|USD)?\s*\$?\s*\d[\d,]*[.,]\d{2}\s*$")
TOTAL = re.compile(r"(?i)\b(grand\s+total|total|balance\s+due|amount\s+due)\b")
HEADING = re.compile(r"(?i)\b(invoice|receipt|bill\s+to|sold\s+to)\b")
_PAGE_OF = re.compile(r"(?i)\bpage\s*(\d{1,3})\s*(?:of|/)\s*(\d{1,3})\b")
_LATER_PAGE = re.compile(r"(?i)\bpage\s*([2-9]|\d{2,})\s*(of|/)\s*\d+|\bcontinued\b|\bcont'?d\b")
# "nvoice": a pen line through the "I" makes OCR read "/nvoice #".
_NUMBER_LABEL = re.compile(r"(?i)(nvoice|\breceipt|\binv)\s*(#|no\.?|number|num\.?)\s*:?")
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
        for match in TOTAL.finditer(line):
            if _AMOUNT.search(line[match.end() :]):
                return True
            # OCR may put a boxed label and its amount on lines of their own: the label
            # alone, or ending its line with a colon ("Grand Total :"). A column heading
            # ("Qty Price Total") is neither.
            rest = line[match.end() :]
            alone = not re.sub(r"[^A-Za-z]", "", line[: match.start()] + rest)
            labelled = re.fullmatch(r"\s*:\s*", rest) is not None
            below = lines[i + 1] if i + 1 < len(lines) else ""
            if (alone or labelled) and _AMOUNT.search(below):
                return True
            # The label ends a line that holds other boxes too ("Phone # ... Total") and
            # the amount sits a little lower, on a line of its own ("$829.50").
            if not rest.strip(" :") and _AMOUNT_ALONE.match(below):
                return True
    return False


def page_of(text: str) -> tuple[int, int] | None:
    """The page's own count, "Page 2 of 3" -> (2, 3); None when not printed or not sane."""
    for match in _PAGE_OF.finditer(text):
        number, count = int(match.group(1)), int(match.group(2))
        if 1 <= number <= count:
            return number, count
    return None


def first_page(text: str) -> bool:
    found = page_of(text)
    return found is not None and found[0] == 1


def last_page(text: str) -> bool:
    found = page_of(text)
    return found is not None and found[0] == found[1]


# Words printed only in an invoice's totals block. Seen with them, a page ends its invoice
# even when OCR could not read the amounts (a pen circle drawn over them). "Total" alone
# is not one of them: it is also a column heading.
TOTALS_BLOCK = re.compile(
    r"(?i)\b(balance\s+due|amount\s+due|total\s+due|grand\s+total|total\s+tax|"
    r"sub[\s-]?total|invoice\s+total)\b"
)


def has_totals_block(text: str) -> bool:
    return TOTALS_BLOCK.search(text) is not None


def ends_document(text: str) -> bool:
    return has_total(text) or last_page(text) or has_totals_block(text)


def starts_document(text: str) -> bool:
    return HEADING.search(text) is not None and _LATER_PAGE.search(text) is None


_ADDRESSEE = re.compile(r"(?i)\b(bill|sold|invoice)\s*to\b")
_INVOICE_LABEL = re.compile(
    r"(?i)(nvoice|\breceipt|\binv)\s*(#|no\.?|number|num\.?)|\binvoice\s*date\b"
)


def header_block(text: str) -> bool:
    """An invoice's own header: who it is billed to, with an invoice number or date label,
    on a page not marked as a later page ("Page 2 of 3", "continued"). Terms printed on the
    back mention "invoice" but have no such block."""
    return (
        _ADDRESSEE.search(text) is not None
        and _INVOICE_LABEL.search(text) is not None
        and _LATER_PAGE.search(text) is None
    )


def _candidates(text: str) -> list[str]:
    found = []
    for token in re.split(r"[\s|]+", text):
        token = token.strip(".,:;()/\\|")  # a pen stroke read as "/" or "|"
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
        # Another invoice number under a heading is another invoice, whatever OCR made of
        # the totals (a pen circle drawn over "$829.50").
        other_invoice = bool(own_number and previous_number) and not same_invoice
        # A heading page with no total, followed by another document's first page, is a
        # back page of the one before (terms that mention "invoice"), not a document.
        following = pages[index + 1] if index + 1 < len(pages) else ""
        next_starts = (starts_document(following) or first_page(following)) and not (
            own_number and invoice_number(following) == own_number
        )
        new = not groups or (
            not same_invoice
            and (
                first_page(text)
                or header_block(text)
                or (other_invoice and starts_document(text))
                or (finished and starts_document(text) and (ends_document(text) or not next_starts))
            )
        )
        if new:
            groups.append([index + 1])
            finished = ends_document(text)
        else:
            groups[-1].append(index + 1)
            finished = finished or ends_document(text)
        previous_number = own_number or previous_number
    # A part with neither a total nor an invoice heading of its own (a back-order list,
    # a cover or terms page) belongs to the document before it.
    merged: list[list[int]] = []
    for group in groups:
        alone = not starts_document(pages[group[0] - 1])
        if merged and alone and not any(has_total(pages[number - 1]) for number in group):
            merged[-1].extend(group)
        else:
            merged.append(group)
    return merged


def pages_label(pages: Sequence[int]) -> str:
    if len(pages) == 1:
        return f"page {pages[0]}"
    return f"pages {pages[0]}-{pages[-1]}"
