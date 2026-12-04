# Ask about documents

A page (`/intake/chat/`, "Ask about documents" in the sidebar) and an API
(`POST /api/v1/intake/chat/`) where a signed-in user asks about the documents they uploaded:
how many transactions, opening and closing balance, total debits and credits, the credit
limit and the credit left on a card, a vendor's total, which documents still need review.

Questions it can answer (from what extraction stored):

| Documents | Questions |
|---|---|
| All | How many documents, of which type, which still need review, which are from March, find "the RBC statement" |
| Bank statements | Opening / closing balance, period, transaction count, total money in and out, largest deposit or withdrawal, lowest and highest balance, the balance on a day, the printed totals, rows by word, date, amount, merchant, month or day |
| Credit cards | New balance (owed), previous balance, statement and due date, credit limit, available credit (printed or worked out), minimum payment, printed payments / purchases / interest / fees / cash advances, totals per card, spending by merchant or month, largest purchase, refunds |
| Receipts and invoices | Vendor, number, dates, subtotal, GST / HST / PST, total, tax together, payment method, line items; across receipts: total spent, at a vendor, per month or per vendor, tax paid |
| Review | Open review issues of a document (up to 5 messages) |

It cannot answer what extraction did not store (a figure that is not printed, a page that
could not be read, rows hidden under a redaction), nor judge accounting questions (which
expense is deductible): it says so instead of guessing.

## How an answer is made

1. The question goes to the Ollama text model with five tools
   (`document_intake/services/chat.py`):
   - `list_documents`: find documents by file name, bank or vendor, type, status, period or
     invoice date; with counts by type and review status;
   - `document_facts`: one document's header values, row count, total debits and credits,
     largest debit and credit, lowest and highest balance (bank), printed summary and totals
     per card (cards), taxes and line items (receipts), open review issues;
   - `find_transactions`: rows of one or all statements, filtered by words, debit or credit,
     dates, amounts and card; sorted by date or size; grouped by merchant, month, day, card
     or document; with count, totals, largest, smallest and average;
   - `receipt_totals`: receipts and invoices added up (total, subtotal, GST, HST, PST), by
     vendor and invoice date, grouped by vendor or month;
   - `balance_on_date`: a bank statement's last printed balance on or before a day.
2. The model chooses the tool and its arguments. **Code** runs it: it reads the latest
   extraction result from the database and adds the amounts up with `Decimal`.
3. The model writes the reply from what the tools returned. At most
   `CHAT_MAX_TOOL_ROUNDS` (4) rounds of tools, then it must answer.
4. Every number in the reply is compared with the tool results and the question. A number
   found in neither is returned in `unverified_numbers` and shown under the answer
   ("Not found in the looked-up data: ... Check it"). The page also shows what was
   looked up under "What was looked up".
5. Numbers from earlier answers do not count: the model must look them up again for each
   question. When the reply has a number no tool returned, the model is asked once more
   to look it up with the tools (or say it was not found); only if it still cannot, the
   number is shown as unchecked.

## Finding the document, whatever the model does

Small models (seen with qwen2.5:7b) stop calling tools after the first answer, guess file
names, or send the document under another argument name. So code does not rely on them:

- The system prompt lists the user's documents with their ids.
- Code finds the document the question names (file and bank names, short names such as
  amex, bmo, rbc, td, cibc, scotia; "cc" / "visa" / "chequing" pick the type) and **looks
  its facts up itself** before the model answers. A follow-up that names no document uses
  the one the last answer looked up, unless it asks about all ("all", "sab", "every").
- That document is also used when the model leaves the document out of a tool call;
  `file`, `id`, `name` are taken as `document`, "merchant" as `description`.
- Dates are checked as whole dates: the day of a date never proves a count.

## The list of transactions

A question about a statement's transactions ("how many transactions in BMO CC", also
"trasaction", "entries", "len den") shows, under the answer, every transaction of that
statement (up to `CHAT_TABLE_MAX_ROWS`, 1000) with the highest and lowest debit and credit
marked, and the totals. Code reads the list from the database; the model only gets a few
rows (`CHAT_MAX_ROWS`) and is told not to list them all. The API returns it as
`transactions_table` (null for other questions).

## Follow-up questions

Each answer kept in the conversation ends with a note of the documents it looked up,
`[Looked up: march.pdf (id ...)]`. A follow-up ("and the credits?") that names no other
document is about that one, and the model calls the tools again with its id. Without the
note, small models answered follow-ups from memory, or about another document.

The model never sees a document's file or text, only what the tools return. A figure from a
document that is not approved yet is said to be "not reviewed yet".

## Who sees what

Every tool goes through `access.visible_documents(user)`: a client sees only their own
documents, staff see all (or whatever `DOCUMENT_SCOPE` says). The conversation is kept by
the page (or the API client) and sent back with each question; nothing is stored on the
server. Logs record the tool names and the time taken, never the question, the answer or a
document's content.

## Credit limit and available credit

Card statements now read `credit_limit`, `available_credit` and `minimum_payment` ("Minimum
payment due", "Minimum amount due") from labelled lines
("Credit limit", "Account Limit", "Available credit", CIBC's "Limit" / "Available"; the
phrases are in `CARD_SUMMARY_LABELS`). A cash advance limit is kept apart. They are shown on
the review page and are not part of any balance check. When a statement prints a limit but
no available credit, the chat works it out as limit minus new balance and says so.

## Settings

| Setting | Default | |
|---|---|---|
| `OLLAMA_CHAT_MODEL` (.env) / `CHAT_MODEL` | text model | Needs tool calling (`qwen2.5:7b` has it) |
| `CHAT_ENABLED` | `True` | Turns the page and the API off |
| `CHAT_TIMEOUT_SECONDS` | 120 | One model turn |
| `CHAT_MAX_TOOL_ROUNDS` | 4 | |
| `CHAT_MAX_HISTORY` | 10 | Earlier turns sent with a question |
| `CHAT_MAX_ROWS` | 25 | Documents or transactions listed per tool call (totals cover all) |
| `CHAT_TABLE_MAX_ROWS` | 1000 | Transactions listed on the page under an answer |
| `CHAT_RATE` | `30/minute` | Questions per user |

## API

```http
POST /api/v1/intake/chat/
{"message": "What are the total debits of the RBC statement?",
 "history": [{"role": "user", "content": "..."}, {"role": "assistant", "content": "..."}]}
```

Answer: `{"answer", "model", "sources": [{"tool", "arguments", "result"}],
"unverified_numbers": [], "documents": [{"id", "file"}], "transactions_table": null,
"history_entry": {"role", "content"}}`. For a follow-up question, send back in `history` the question and
`history_entry` (not `answer`): it carries the note of the documents looked up.
The model being down gives 503; a model that cannot call tools gives 502 with Ollama's
reason.

The answers are as good as the stored results and the model's reading of the question:
check a figure on the review page before relying on it.
