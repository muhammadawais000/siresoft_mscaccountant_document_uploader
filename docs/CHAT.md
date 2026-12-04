# Ask about documents

A page (`/intake/chat/`, "Ask about documents" in the sidebar) and an API
(`POST /api/v1/intake/chat/`) where a signed-in user asks about the documents they uploaded:
how many transactions, opening and closing balance, total debits and credits, the credit
limit and the credit left on a card, a vendor's total, which documents still need review.

## How an answer is made

1. The question goes to the Ollama text model with three tools
   (`document_intake/services/chat.py`):
   - `list_documents`: find documents by file name, bank or vendor, type, status;
   - `document_facts`: one document's header values, row count, total debits and credits,
     credit limit and available credit, open review issues;
   - `find_transactions`: rows of one or all documents, filtered by words, debit or credit,
     dates and amounts, with their count and totals.
2. The model chooses the tool and its arguments. **Code** runs it: it reads the latest
   extraction result from the database and adds the amounts up with `Decimal`.
3. The model writes the reply from what the tools returned. At most
   `CHAT_MAX_TOOL_ROUNDS` (4) rounds of tools, then it must answer.
4. Every number in the reply is compared with the tool results and the question. A number
   found in neither is returned in `unverified_numbers` and shown under the answer
   ("Not found in the looked-up data: ... Check it"). The page also shows what was
   looked up under "What was looked up".

The model never sees a document's file or text, only what the tools return. A figure from a
document that is not approved yet is said to be "not reviewed yet".

## Who sees what

Every tool goes through `access.visible_documents(user)`: a client sees only their own
documents, staff see all (or whatever `DOCUMENT_SCOPE` says). The conversation is kept by
the page (or the API client) and sent back with each question; nothing is stored on the
server. Logs record the tool names and the time taken, never the question, the answer or a
document's content.

## Credit limit and available credit

Card statements now read `credit_limit` and `available_credit` from labelled lines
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
| `CHAT_RATE` | `30/minute` | Questions per user |

## API

```http
POST /api/v1/intake/chat/
{"message": "What are the total debits of the RBC statement?",
 "history": [{"role": "user", "content": "..."}, {"role": "assistant", "content": "..."}]}
```

Answer: `{"answer", "model", "sources": [{"tool", "arguments", "result"}],
"unverified_numbers": []}`. The model being down gives 503; a model that cannot call tools
gives 502 with Ollama's reason.

The answers are as good as the stored results and the model's reading of the question:
check a figure on the review page before relying on it.
