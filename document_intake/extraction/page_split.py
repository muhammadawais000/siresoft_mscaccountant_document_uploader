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
  back-order list printed "Page 1 of 1"). Not so a later page ("Page 2 of 2") whose
  invoice number is plainly another one (more than one character apart, so that one
  character OCR misread does not count): it starts a part of its own.
* Pages of one invoice scanned apart ("Page 1 of 2" last in the file, its "Page 2 of 2"
  earlier) are put together again when both carry the same invoice number and their page
  counts fit: one part, its pages in the invoice's order (8, then 2).
* "Continued" means two things by where it is printed. At the foot of a page ("CONTINUED"
  in the order-total box) the invoice goes on: the next page is part of it, unless that
  page plainly prints another invoice number. At the top of a page ("Invoice 1234 -
  continued", "continued from") the page is a later page of the invoice before it.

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
_LATER_COUNT = re.compile(r"(?i)\bpage\s*([2-9]|\d{2,})\s*(of|/)\s*\d+|\bcontinued\s+from\b")
_CONTINUED = re.compile(r"(?i)\bcontinued\b|\bcont'?d\b")
# Of a page's lines, those from this share on are its foot.
FOOT_FROM = 0.6
# "nvoice": a pen line through the "I" makes OCR read "/nvoice #".
_NUMBER_LABEL = re.compile(r"(?i)(nvoice|\breceipt|\binv)\s*(#|no\.?|number|num\.?)\s*:?")
# "INVOICE: 6331004", "INVOICE 06344713", or "INVOICE" with the number under it.
_BARE_LABEL = re.compile(r"(?i)\binvoice\b\s*[:'`\u00b4]?\s*")  # OCR: a tick for ":"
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


def _continued_at(text: str) -> list[float]:
    """Where "continued" is printed: each as its line's place on the page (0 top, 1 foot)."""
    lines = _lines(text)
    return [i / max(len(lines) - 1, 1) for i, line in enumerate(lines) if _CONTINUED.search(line)]


def continues_on_next(text: str) -> bool:
    """ "CONTINUED" at the foot of the page: the invoice goes on on the next page."""
    return any(at >= FOOT_FROM for at in _continued_at(text))


def later_page(text: str) -> bool:
    """Marked as a later page of its document: "Page 2 of 3", "continued from", or
    "continued" near the top of the page."""
    if _LATER_COUNT.search(text) is not None:
        return True
    return any(at < FOOT_FROM for at in _continued_at(text))


def starts_document(text: str) -> bool:
    return HEADING.search(text) is not None and not later_page(text)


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
        and not later_page(text)
    )


def _candidates(text: str) -> list[str]:
    found = []
    for token in re.split(r"[\s|]+", text):
        token = token.strip(".,:;()/\\|")  # a pen stroke read as "/" or "|"
        if _NUMBER.fullmatch(token) and not _DATE_LIKE.match(token):
            found.append(token)
    return found


def invoice_number(text: str) -> str:
    """The number printed with an "Invoice #", "Invoice No" or "Invoice Number" label, on
    its line or the next; or with a bare "Invoice" label ("INVOICE: 6331004", "INVOICE
    06344713", or "INVOICE" with only the number on the line under it). "" when not found.
    Used only to tell the pages of one invoice from another's."""
    lines = _lines(text)
    below_of = [lines[i + 1] if i + 1 < len(lines) else "" for i in range(len(lines))]
    for line, below in zip(lines, below_of, strict=True):
        match = _NUMBER_LABEL.search(line)
        if match is None:
            continue
        same_line = _candidates(line[match.end() :])
        if same_line:
            return same_line[0]
        under = _candidates(below)
        if under:
            return under[-1]
    for line, below in zip(lines, below_of, strict=True):
        for match in _BARE_LABEL.finditer(line):
            rest = line[match.end() :].split()
            if rest:
                # The number right after the label, not a word ("Invoice To", "Invoice Date").
                first = _candidates(rest[0])
                if first:
                    return first[0]
                continue
            # The label ends its line: only a number on the line under it ("INVOICE" over
            # "06344713"), not an address or a phone number among other words.
            under = below.split()
            if len(under) == 1 and _candidates(under[0]):
                return _candidates(under[0])[0]
    return ""


def same_number(one: str, other: str) -> bool:
    """The same invoice number, also when OCR read one character more or less ("06344713"
    and "106344713"). A changed character is not: 19218 and 19219 are two invoices."""
    if one == other:
        return True
    if abs(len(one) - len(other)) != 1:
        return False
    short, long = sorted((one, other), key=len)
    return any(long[:i] + long[i + 1 :] == short for i in range(len(long)))


def nearly_same(one: str, other: str) -> bool:
    """The same invoice number, or one OCR misread by a single character ("93422784" and
    "93422764", "18876" and "1887")."""
    if one == other:
        return True
    if abs(len(one) - len(other)) > 1:
        return False
    if len(one) == len(other):
        return sum(a != b for a, b in zip(one, other, strict=True)) <= 1
    short, long = sorted((one, other), key=len)
    return any(long[:i] + long[i + 1 :] == short for i in range(len(long)))


def page_groups(pages: Sequence[str]) -> list[list[int]]:
    """Page numbers (from 1) of each document in the file, in the file's order of the
    documents; within one, in the document's own order (usually the file's)."""
    groups: list[list[int]] = []
    finished = False
    previous_number = ""
    for index, text in enumerate(pages):
        own_number = invoice_number(text)
        same_invoice = bool(own_number and previous_number) and same_number(
            own_number, previous_number
        )
        # The page before said "CONTINUED" at its foot: this page is still that invoice.
        carried = index > 0 and continues_on_next(pages[index - 1])
        # A later page of another invoice: its first page is elsewhere in the file.
        stray = (
            bool(own_number and previous_number)
            and later_page(text)
            and not nearly_same(own_number, previous_number)
        )
        # Another invoice number under a heading is another invoice, whatever OCR made of
        # the totals (a pen circle drawn over "$829.50").
        other_invoice = bool(own_number and previous_number) and not same_invoice
        # A heading page with no total, followed by another document's first page, is a
        # back page of the one before (terms that mention "invoice"), not a document.
        following = pages[index + 1] if index + 1 < len(pages) else ""
        next_starts = (
            (starts_document(following) or first_page(following))
            and not continues_on_next(text)
            and not (own_number and same_number(invoice_number(following), own_number))
        )
        new = not groups or (
            not same_invoice
            and (
                stray
                or first_page(text)
                or (other_invoice and starts_document(text))
                or (
                    not carried
                    and (
                        header_block(text)
                        or (
                            finished
                            and starts_document(text)
                            and (ends_document(text) or not next_starts)
                        )
                    )
                )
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
        if (
            merged
            and alone
            and not any(has_total(pages[number - 1]) for number in group)
            and not _other_number(pages, merged[-1], group)
        ):
            merged[-1].extend(group)
        else:
            merged.append(group)
    return _rejoined(pages, merged)


def _numbers(pages: Sequence[str], group: Sequence[int]) -> set[str]:
    return {number for page in group if (number := invoice_number(pages[page - 1]))}


def _other_number(pages: Sequence[str], before: Sequence[int], group: Sequence[int]) -> bool:
    """``group`` prints an invoice number plainly not one of ``before``'s."""
    mine, theirs = _numbers(pages, group), _numbers(pages, before)
    return bool(mine and theirs) and not any(nearly_same(a, b) for a in mine for b in theirs)


def _counts(pages: Sequence[str], group: Sequence[int]) -> list[tuple[int, int]] | None:
    """Each page's own count ("Page 2 of 2"); None when a page has none."""
    found = []
    for page in group:
        count = page_of(pages[page - 1])
        if count is None:
            return None
        found.append(count)
    return found


def _rejoined(pages: Sequence[str], groups: list[list[int]]) -> list[list[int]]:
    """Put an invoice's pages together again when they were scanned apart: a part that
    starts on a later page joins the part with its first page, when both print the same
    invoice number and their page counts fit together (same "of n", no page twice)."""
    groups = [list(group) for group in groups]
    for stray in list(groups):
        counts = _counts(pages, stray)
        if not counts or counts[0][0] == 1:
            continue  # not a part that starts on a later page
        numbers = _numbers(pages, stray)
        if len(numbers) != 1:
            continue
        for home in groups:
            if home is stray or _numbers(pages, home) != numbers:
                continue
            home_counts = _counts(pages, home)
            if not home_counts or home_counts[0][0] != 1:
                continue
            together = home_counts + counts
            if len({total for _, total in together}) != 1:
                continue
            if len({number for number, _ in together}) != len(together):
                continue  # a page twice: not the same scan
            order = sorted(zip(together, home + stray, strict=True))
            home[:] = [page for _, page in order]
            groups.remove(stray)
            break
    return groups


def pages_label(pages: Sequence[int]) -> str:
    """ "page 3", "pages 3-4", or "pages 8, 2" for pages not in a row."""
    if len(pages) == 1:
        return f"page {pages[0]}"
    if list(pages) == list(range(pages[0], pages[0] + len(pages))):
        return f"pages {pages[0]}-{pages[-1]}"
    return "pages " + ", ".join(str(page) for page in pages)
