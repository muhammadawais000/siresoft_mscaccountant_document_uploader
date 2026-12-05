# A statement from a new bank

Credit card statements in PDF are read by code, not by the model, whenever every transaction
line in the text has the usual shape: transaction date, posting date, details, amount (with or
without a reference number first, pre-tax and tax columns, or a side box after the amount).
That covers the statements tested so far (BMO, TD, CIBC, Scotia, Amex). The model is then
asked at most once, for summary values the text does not label. Scans, photos and layouts
whose rows do not have that shape go to the model, page by page, and code checks its answer.

Either way the result is checked: closing balance, purchases and payments totals, row count
and totals per card. When a check fails on a correct statement, find out what the code could
not read:

```bash
docker compose exec web python manage.py inspect_statement /path/to/statement.pdf
```

It shows, without calling the model and without storing anything:

- the route (PDF text or vision for scans) and readable characters per page;
- how many transaction lines were found, and which pages go to the model;
- card sections and printed totals per card;
- every summary value found next to its label, and what is "not found".

## Fixing it

| What `inspect_statement` shows | What to do |
|---|---|
| A summary value "not found", but the PDF prints it | Add the bank's wording to `DOCUMENT_INTAKE["CARD_SUMMARY_LABELS"]` in `config/settings/base.py` (lower case; spaces optional; `&` also matches "and" and "/"), then restart |
| Transaction lines "not found" | The row layout is new: send the PDF to the developer |
| Route VISION for a digital PDF | Its text layer is masked or empty: it is treated as a scan (no row count, always needs review) |

Example: a bank that prints "Balance brought forward $10.00":

```python
from document_intake.conf import DEFAULTS

LABELS = DEFAULTS["CARD_SUMMARY_LABELS"]
DOCUMENT_INTAKE = {
    # ... existing settings ...
    "CARD_SUMMARY_LABELS": {
        **LABELS,
        "previous_balance": [*LABELS["previous_balance"], "balance brought forward"],
    },
}
```

Then reprocess the statement. Every bank layout that needed a fix should also get a test with
invented names (see `tests/card_fixtures.py`), so later changes never break it.

Layouts covered by tests: BMO (cards with sections and tax columns), TD, CIBC (payments under
their own heading, without a minus), Scotia (reference number before the dates, "500.00-").

## Scans and photos

A scan or photo has no text layer. The vision model reads the image, and Tesseract OCR reads
the page separately; OCR's text is never sent to the model. A scanned PDF is rendered again
for OCR at `OCR_DPI` (300), because the model's images can be small (`INTAKE_MAX_IMAGE_EDGE_PX`
900 on an 8 GB GPU) and Tesseract then misses amounts in shaded summary boxes. Each page is
read twice: in `OCR_PAGE_MODE` (4, lines kept), then in `OCR_AMOUNTS_PAGE_MODE` (11, sparse),
whose extra amounts are added on one line "[More amounts read by OCR: ... ]" (0 turns it off).
The code then checks the model's numbers against OCR's text, as it does with a PDF's own text:

- an amount the OCR text does not show is flagged, and the statement needs review;
- if OCR and the model disagree on a sign, OCR's is used and the statement needs review;
- the row count from OCR only asks for a look (OCR can join or split lines);
- receipts and invoices: subtotal, taxes and total must appear in the OCR text.
- an interest rate chart row ("Purchases & Fees 19.99 $3,261.53", RBC) is never a summary
  value: not fees 19.99, and a balance printed only there is not taken as purchases;
- when no summary total could be read by its label, the model's totals are used only if
  they fit: when the transactions add up exactly from the previous to the new balance, a
  model total that differs (RBC's minimum payment read as payments) is not used, and a
  note says so. This is decided when the statement is shown, so older results benefit too.

The review page shows "Vision model, checked with OCR". Without Tesseract installed
(`OCR_ENABLED`, `OCR_COMMAND` in `DOCUMENT_INTAKE`) the vision model's answer stands alone and
scans are checked by arithmetic only. Tesseract is part of the Docker image (English and
French); set `OCR_LANGUAGES` to `eng+fra` for French documents.

## Bank account statements

Bank statements follow the same idea, with one more help: the running balance.

- **Digital PDFs**: rows are read by code when each transaction line ends in its amounts
  (amount and balance, or withdrawal / deposit / balance with "-" for the empty column).
  Tested: BMO business (overdraft, every row with a balance), CIBC line of credit (negative
  balances), a three-column layout with "-" placeholders, and TD business chequing (the
  date after the amount, a balance only at a day's end, "OD" for an overdrawn balance). The
  model is not called, unless the text labels neither the balances nor the period.
- **Long days**: between two printed balances up to 16 rows are solved from the balances
  alone. A longer stretch (TD prints one balance a day) is accepted when the printed
  columns add up to the balances exactly; those rows show `decided_by: column`.
- **A layout the text lines do not fit**: the rows are read again by column position
  (`extraction/bank_layout.py`), from the heading line ("Date Description Withdrawals
  Deposits Balance", also printed on two lines). If a bank names a column differently
  ("Paid out", "Money in"), add the word to `BANK_COLUMN_HEADINGS` in settings; no code.
  Balances with "OD"/"DR" are overdrawn, "CR" in funds.
- **Scanned PDFs**: Tesseract reads each page again at `OCR_DPI` (300) with every word's
  position (`extraction/ocr_layout.py`), and the same column reader places the amounts. Pages
  whose rows add up to the printed balances need no model; only the other pages go to the
  vision model. OCR misreads ("8" read as "3") make a stretch not add up, so they are caught,
  not stored. When no heading is found (Scotia's shaded heading) or Tesseract fails, the
  vision model reads every page, as before. If the vision model is down, the OCR reading is
  kept for review instead of failing the document. `BANK_ROWS_FROM_OCR: False` turns it off.
  On scans the column reader forgives OCR's usual slips: a heading word one letter off
  ("Batance"), a speck under an amount column read as ",", and an amount inside a
  description ("40 Drs @ 0.75") is not taken for a row. Amounts hidden under a redaction
  cannot be read by OCR or the model: the balance check flags their page for the reviewer.
- **Other scans and layouts**: the model copies each page (`BANK_PAGE_SCHEMA`): the amount
  under the column it is printed in, and a balance only where one is printed.
- **Withdrawal or deposit is decided by code**: between two printed balances the rows must
  add up to the change (deposits raise it, withdrawals lower it; an overdraft is negative,
  "-8,140.95" or "67475.70-"). Code finds the split that adds up, so a column the model
  mixed up, or a "DEPOSIT" row that is really a fee, still lands on the right side. When two
  splits add up equally (the same amount out and back in), the printed column decides and the
  rows get a "check the column" warning.
- A balance the model copied onto a row without one is dropped. An amount the balances do
  not prove is looked up in the PDF text or OCR and flagged when it is not there.
- Dates: a day's date printed once applies to the rows under it (RBC, CIBC), or to the rows
  above it when the date is printed with the day's last balance (Scotia "0102").
- Checks on the review page: closing balance, every printed running balance, and the
  printed totals and counts ("Total deposits & credits (26)", "Closing totals", Scotia's page
  footers) against the rows.

Label wording lives in `DOCUMENT_INTAKE["BANK_SUMMARY_LABELS"]`, institution names in
`BANK_NAMES`. `BANK_MODEL_BY_PAGE: False` switches back to the older single request.
