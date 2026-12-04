"""Ask about your documents: the model picks a tool, code reads the answer from the database.

The model never works out a number. It chooses which tool to run (find documents, one
document's facts, its transactions) and with which arguments; the tools read the stored
extraction results and add amounts up with ``Decimal``. The model then writes the reply
from what the tools returned, and the reply carries those results (``sources``) so the
page can show the figures it was based on.

Every tool sees only the documents the asking user may see (``access.visible_documents``),
like the rest of the module. Never put document content in log records: tool names and
counts only.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import re
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any

from django.db.models import OuterRef, Q, QuerySet, Subquery

from document_intake.conf import intake_settings
from document_intake.exceptions import ExtractionError
from document_intake.models import (
    DocType,
    Document,
    DocumentStatus,
    ExtractedField,
    ExtractedLine,
    ExtractionResult,
    ValidationIssue,
)
from document_intake.providers.base import ExtractionProvider, ToolCall, get_provider

from . import access

logger = logging.getLogger(__name__)

ROLES = ("user", "assistant")
MAX_MESSAGE_CHARS = 2000
MAX_TOOL_CALLS_PER_ROUND = 5
NO_ANSWER = "I could not find an answer to that in your documents."

SYSTEM_PROMPT = (
    "You answer questions about the documents a client uploaded to an accounting firm: bank "
    "statements, credit card statements, receipts and invoices. Today is {today}.\n"
    "- Look facts up with the tools. Never guess a number and never add numbers up yourself: "
    "copy amounts, dates and counts exactly as a tool returns them.\n"
    "- When the question names a document loosely (a bank, a month, a file name), find it "
    "first with list_documents, then ask document_facts or find_transactions with its id.\n"
    "- If a tool returns an error or nothing, say so plainly.\n"
    "- If a document's review_status is not approved, say its figures are not reviewed yet.\n"
    "- Bank statements: debits are money out, credits are money in. Credit cards: debits are "
    "purchases and charges, credits are payments and refunds.\n"
    "- If no tool found the document or the value, do not give a number: say it was not "
    "found and ask which document is meant.\n"
    "- Reply briefly, in the language of the question (English, Urdu or Roman Urdu)."
)


@dataclass
class ChatAnswer:
    answer: str
    model: str
    sources: list[dict[str, Any]] = field(default_factory=list)
    # Numbers in the answer that no tool returned (nor the question): the model may have
    # made them up. Shown with the answer so a person checks them.
    unverified_numbers: list[str] = field(default_factory=list)


_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I)
_NUMBER = re.compile(r"(?<![\w.])-?\d[\d,]*(?:\.\d+)?")


def _numbers(text: str) -> dict[Decimal, str]:
    found = {}
    for token in _NUMBER.findall(text):
        try:
            found[Decimal(token.replace(",", ""))] = token
        except InvalidOperation:
            continue
    return found


def unverified_numbers(answer: str, *seen: str) -> list[str]:
    """Numbers in ``answer`` that appear in none of the ``seen`` texts (as values: "1,012.5"
    and "1012.50" are the same number). A date's parts count as numbers too."""
    known = set()
    for text in seen:
        known |= {abs(value) for value in _numbers(_UUID.sub(" ", text))}
    return [token for value, token in _numbers(answer).items() if abs(value) not in known]


# ------------------------------------------------------------------------ the tools

TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "list_documents",
            "description": (
                "Find the user's documents. Returns id, file name, type, review status, "
                "institution and statement period of each, newest first."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "search": {
                        "type": "string",
                        "description": "Words from the file name or the bank / vendor name.",
                    },
                    "doc_type": {
                        "type": "string",
                        "enum": [t for t in DocType.values if t != DocType.AUTO],
                    },
                    "status": {"type": "string", "enum": list(DocumentStatus.values)},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "document_facts",
            "description": (
                "Everything known about one document: type, status, institution, period, "
                "opening and closing balance, number of transactions, total debits and "
                "credits, credit limit and available credit (cards), totals and taxes "
                "(receipts and invoices), open review issues."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "document": {
                        "type": "string",
                        "description": "The document id from list_documents, or its file name.",
                    }
                },
                "required": ["document"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "find_transactions",
            "description": (
                "Transactions of one document, or of all the user's documents when no "
                "document is given, with their count and totals. Filter by words in the "
                "description, debit or credit, dates and amounts."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "document": {"type": "string", "description": "Document id or file name."},
                    "text": {"type": "string", "description": "Words in the description."},
                    "kind": {"type": "string", "enum": ["debit", "credit"]},
                    "date_from": {"type": "string", "description": "YYYY-MM-DD"},
                    "date_to": {"type": "string", "description": "YYYY-MM-DD"},
                    "min_amount": {"type": "number"},
                    "max_amount": {"type": "number"},
                },
            },
        },
    },
]


class ToolError(Exception):
    """A tool could not do what was asked; its message goes back to the model."""


def _latest_results(documents: QuerySet[Document]) -> QuerySet[ExtractionResult]:
    latest = ExtractionResult.objects.filter(document=OuterRef("document")).order_by("-version")
    return ExtractionResult.objects.filter(
        document__in=documents, pk=Subquery(latest.values("pk")[:1])
    )


def _type_label(document: Document) -> str:
    return str(dict(DocType.choices).get(document.effective_doc_type, document.doc_type))


def _fields(result: ExtractionResult | None) -> dict[str, str]:
    if result is None:
        return {}
    rows = ExtractedField.objects.filter(result=result)
    return {f.key: f.normalized_value or f.value for f in rows if (f.normalized_value or f.value)}


def _brief(document: Document, fields: Mapping[str, str]) -> dict[str, Any]:
    return {
        "id": str(document.pk),
        "file": document.original_filename,
        "type": _type_label(document),
        "review_status": document.get_status_display(),
        "uploaded": document.created_at.date().isoformat(),
        "institution": fields.get("institution_name") or fields.get("vendor_name"),
        "period_start": fields.get("statement_period_start"),
        "period_end": fields.get("statement_period_end") or fields.get("invoice_date"),
    }


NAME_KEYS = ("institution_name", "vendor_name")
# Words that name no particular document ("the RBC statement", "my_visa.pdf").
GENERIC_WORDS = frozenset(
    {"the", "my", "of", "for", "a", "an", "statement", "statements", "document", "documents"}
    | {"file", "pdf", "account", "ki", "ka", "ke", "wali", "wala"}
)


def search_words(text: str) -> list[str]:
    """Words to look for: split at spaces, "_" and "-", without the generic ones."""
    words = re.findall(r"[^\W_]+", str(text or "").lower())
    return [w for w in words if w not in GENERIC_WORDS and (len(w) > 1 or w.isdigit())]


def list_documents(user: Any, search: str = "", doc_type: str = "", status: str = "") -> Any:
    documents = access.visible_documents(user)
    if doc_type:
        documents = documents.filter(Q(doc_type=doc_type) | Q(detected_doc_type=doc_type))
    if status:
        documents = documents.filter(status=status)
    for word in search_words(search):
        named = ExtractedField.objects.filter(key__in=NAME_KEYS, value__icontains=word)
        documents = documents.filter(
            Q(original_filename__icontains=word) | Q(results__in=named.values("result"))
        )
    limit = int(intake_settings.CHAT_MAX_ROWS)
    page = list(documents.distinct().order_by("-created_at")[:limit])
    fields = _fields_of(page)
    found = [_brief(document, fields.get(document.pk, {})) for document in page]
    return {"count": len(found), "documents": found}


def _fields_of(documents: Sequence[Document]) -> dict[Any, dict[str, str]]:
    """Each document's latest header values, in two queries."""
    ids = [document.pk for document in documents]
    results = _latest_results(Document.objects.filter(pk__in=ids)).values_list("pk", "document")
    owner = dict(results)
    found: dict[Any, dict[str, str]] = {}
    for row in ExtractedField.objects.filter(result__in=owner):
        if value := row.normalized_value or row.value:
            found.setdefault(owner[row.result_id], {})[row.key] = value
    return found


def _resolve(user: Any, reference: str) -> Document:
    """The one document the model means: an id, or words of its file or bank name."""
    reference = str(reference or "").strip()
    if not reference:
        raise ToolError("No document was named. Use list_documents to find its id.")
    documents = access.visible_documents(user)
    try:
        document = documents.filter(pk=uuid.UUID(reference)).first()
    except ValueError:
        document = None
    if document is not None:
        return document
    matches = list_documents(user, search=reference)["documents"]
    if len(matches) == 1:
        return documents.get(pk=matches[0]["id"])
    if not matches:
        raise ToolError(f"No document matches '{reference[:80]}'.")
    raise ToolError(
        "Several documents match; ask which one, or use an id: "
        + "; ".join(f"{m['id']} ({m['file']}, {m['period_end'] or m['uploaded']})" for m in matches)
    )


def _money(value: Decimal) -> str:
    return f"{value:.2f}"


def _sum(lines: Sequence[ExtractedLine], key: str) -> tuple[int, Decimal]:
    values = [getattr(line, key) for line in lines if getattr(line, key)]
    return len(values), sum(values, Decimal("0"))


def document_facts(user: Any, document: str = "") -> Any:
    found = _resolve(user, document)
    result = found.latest_result()
    if result is None:
        return {**_brief(found, {}), "note": "Not read yet: no extraction result."}
    fields = _fields(result)
    lines = list(ExtractedLine.objects.filter(result=result))
    facts: dict[str, Any] = _brief(found, fields)
    facts["values"] = {k: v for k, v in fields.items() if k not in ("institution_name",)}
    debits, debit_total = _sum(lines, "debit")
    credits, credit_total = _sum(lines, "credit")
    facts["transactions"] = len(lines)
    if found.effective_doc_type in (DocType.BANK_STATEMENT, DocType.CREDIT_CARD_STATEMENT):
        facts.update(
            debit_count=debits,
            total_debits=_money(debit_total),
            credit_count=credits,
            total_credits=_money(credit_total),
        )
        limit, closing = (
            _decimal(fields.get("credit_limit")),
            _decimal(fields.get("closing_balance")),
        )
        if "available_credit" not in fields and limit is not None and closing is not None:
            facts["available_credit_calculated"] = _money(limit - closing)
            facts["available_credit_note"] = "credit limit minus closing balance; not printed"
    issues = ValidationIssue.objects.filter(result=result, resolved=False)
    facts["open_review_issues"] = issues.count()
    if found.status != DocumentStatus.APPROVED:
        facts["note"] = "Not approved yet: a reviewer may still correct these figures."
    return facts


def _decimal(value: Any) -> Decimal | None:
    if value in (None, ""):
        return None
    try:
        return Decimal(str(value))
    except InvalidOperation:
        return None


def _date(value: Any, name: str) -> dt.date | None:
    if not value:
        return None
    try:
        return dt.date.fromisoformat(str(value)[:10])
    except ValueError as exc:
        raise ToolError(f"{name} must be a date as YYYY-MM-DD.") from exc


def find_transactions(
    user: Any,
    document: str = "",
    text: str = "",
    kind: str = "",
    date_from: str = "",
    date_to: str = "",
    min_amount: Any = None,
    max_amount: Any = None,
) -> Any:
    documents = access.visible_documents(user)
    if document:
        documents = documents.filter(pk=_resolve(user, document).pk)
    lines = ExtractedLine.objects.filter(result__in=_latest_results(documents)).select_related(
        "result__document"
    )
    for word in str(text or "").split():
        lines = lines.filter(description__icontains=word)
    if kind == "debit":
        lines = lines.filter(debit__gt=0)
    elif kind == "credit":
        lines = lines.filter(credit__gt=0)
    if start := _date(date_from, "date_from"):
        lines = lines.filter(date__gte=start)
    if end := _date(date_to, "date_to"):
        lines = lines.filter(date__lte=end)
    low, high = _decimal(min_amount), _decimal(max_amount)
    found = list(lines.order_by("result__document__created_at", "result", "line_no"))
    if low is not None or high is not None:

        def size(line: ExtractedLine) -> Decimal:
            return line.debit or line.credit or abs(line.amount or Decimal("0"))

        found = [
            x
            for x in found
            if (low is None or size(x) >= low) and (high is None or size(x) <= high)
        ]
    debits, debit_total = _sum(found, "debit")
    credits, credit_total = _sum(found, "credit")
    limit = int(intake_settings.CHAT_MAX_ROWS)
    rows = [
        {
            "file": line.result.document.original_filename,
            "date": line.date.isoformat() if line.date else None,
            "description": line.description[:120],
            "debit": _money(line.debit) if line.debit else None,
            "credit": _money(line.credit) if line.credit else None,
            "amount": _money(line.amount) if line.amount is not None else None,
        }
        for line in found[:limit]
    ]
    return {
        "count": len(found),
        "debit_count": debits,
        "total_debits": _money(debit_total),
        "credit_count": credits,
        "total_credits": _money(credit_total),
        "shown": len(rows),
        "transactions": rows,
    }


RUNNERS: dict[str, Callable[..., Any]] = {
    "list_documents": list_documents,
    "document_facts": document_facts,
    "find_transactions": find_transactions,
}


def run_tool(user: Any, call: ToolCall) -> Any:
    """The tool's result, or ``{"error": ...}`` for the model to read. Unknown arguments
    are dropped (models sometimes add their own)."""
    runner = RUNNERS.get(call.name)
    if runner is None:
        return {"error": f"There is no tool called {call.name[:40]}."}
    spec = next(t["function"] for t in TOOLS if t["function"]["name"] == call.name)
    allowed = spec["parameters"]["properties"].keys()
    arguments = {k: v for k, v in call.arguments.items() if k in allowed and v not in (None, "")}
    try:
        return runner(user, **arguments)
    except ToolError as exc:
        return {"error": str(exc)}
    except (TypeError, ValueError):
        return {"error": "The arguments did not fit this tool."}


# --------------------------------------------------------------------- the conversation


def clean_history(history: Any) -> list[dict[str, str]]:
    """The last CHAT_MAX_HISTORY turns the page sends back, as plain user/assistant text."""
    turns = []
    for turn in history if isinstance(history, list) else []:
        if not isinstance(turn, dict) or turn.get("role") not in ROLES:
            continue
        content = str(turn.get("content") or "").strip()[:MAX_MESSAGE_CHARS]
        if content:
            turns.append({"role": str(turn["role"]), "content": content})
    return turns[-int(intake_settings.CHAT_MAX_HISTORY) :]


def ask(
    user: Any,
    question: str,
    history: Any = None,
    provider: ExtractionProvider | None = None,
) -> ChatAnswer:
    """Answer one question. Raises ProviderUnavailable / ExtractionError like extraction."""
    if not intake_settings.CHAT_ENABLED:
        raise ExtractionError("Questions about documents are turned off (CHAT_ENABLED).")
    question = str(question or "").strip()[:MAX_MESSAGE_CHARS]
    if not question:
        raise ExtractionError("Type a question.")
    provider = provider or get_provider()
    system = SYSTEM_PROMPT.format(today=dt.date.today().isoformat())
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": system},
        *clean_history(history),
        {"role": "user", "content": question},
    ]
    sources: list[dict[str, Any]] = []
    started = time.monotonic()
    model = ""
    reply_text = ""
    rounds = int(intake_settings.CHAT_MAX_TOOL_ROUNDS)
    for round_number in range(rounds + 1):
        # The last round offers no tools, so the model has to answer with what it has.
        reply = provider.chat(messages, TOOLS if round_number < rounds else [])
        model = reply.model_name
        reply_text = reply.content.strip()
        if not reply.tool_calls:
            break
        calls = reply.tool_calls[:MAX_TOOL_CALLS_PER_ROUND]
        messages.append(
            {
                "role": "assistant",
                "content": reply.content,
                "tool_calls": [
                    {"function": {"name": c.name, "arguments": c.arguments}} for c in calls
                ],
            }
        )
        for call in calls:
            result = run_tool(user, call)
            sources.append({"tool": call.name, "arguments": call.arguments, "result": result})
            messages.append({"role": "tool", "tool_name": call.name, "content": json.dumps(result)})
    logger.info(
        "document question answered",
        extra={
            "tools": [source["tool"] for source in sources],
            "duration_ms": int((time.monotonic() - started) * 1000),
        },
    )
    answer = reply_text or NO_ANSWER
    unverified = unverified_numbers(
        answer,
        json.dumps([source["result"] for source in sources]),
        question,
        *(turn["content"] for turn in clean_history(history)),
    )
    return ChatAnswer(answer, model, sources, unverified)
