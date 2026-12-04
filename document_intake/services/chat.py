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
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

from django.db.models import OuterRef, Q, QuerySet, Subquery

from document_intake.conf import intake_settings
from document_intake.exceptions import ExtractionError
from document_intake.extraction import parsing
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
CENT = Decimal("0.01")
STATEMENT_TYPES = (DocType.BANK_STATEMENT, DocType.CREDIT_CARD_STATEMENT)

SYSTEM_PROMPT = (
    "You answer questions about the documents a client uploaded to an accounting firm: bank "
    "statements, credit card statements, receipts and invoices. Today is {today}.\n"
    "- Look facts up with the tools for every question, also for a follow-up: an earlier "
    "answer is not a source. Never guess a number and never add, subtract or average numbers "
    "yourself: copy amounts, dates and counts exactly as a tool returns them.\n"
    "- How many transactions: give the count, and the largest and smallest debit and "
    "credit from the tool result (date, description, amount). The page lists every "
    "transaction under your answer: do not list them all.\n"
    "- Never copy the [Looked up: ...] or [This question names: ...] notes into a reply.\n"
    "- A tool result may already follow the question (code looked the document up): "
    "answer from it, and call another tool only for what it does not have.\n"
    "- Earlier answers end with [Looked up: file (id ...)]. A follow-up that names no other "
    "document is about the document looked up last: call the tool again with that id.\n"
    "- The user's documents are listed below with their ids. Pass the id as the document "
    "argument; never make up a file name or add a date to it. When the question ends with "
    "[This question names: ...], use that id. If it is unclear which document is meant, "
    "ask, naming the candidates.\n"
    "- find_transactions: the document goes in document; text is only for words in the "
    "transaction descriptions (a merchant such as Amazon), never the bank's name.\n"
    "- Totals, counts, largest or smallest, averages, by month, by day, by merchant or by "
    "card: find_transactions (filters, sort, group_by). Receipts and invoices across "
    "documents (spent at a vendor, tax paid, per month): receipt_totals. The balance on a "
    "day: balance_on_date.\n"
    "- If a tool returns an error or nothing, say so plainly.\n"
    "- If a document's review_status is not approved, still give its figures, then add that "
    "they are not reviewed yet.\n"
    "- Bank statements: debits are money out, credits are money in. Credit cards: debits are "
    "purchases and charges, credits are payments and refunds; the closing balance is the "
    "amount owed. A value marked calculated is not printed: say so.\n"
    "- If no tool found the document or the value, do not give a number: say it was not "
    "found and ask which document is meant.\n"
    "- Reply briefly, in the language of the question (English, Urdu or Roman Urdu)."
)
CORRECTION = (
    "These numbers in your answer were not returned by any tool: {numbers}. Look them up "
    "now with the tools and answer the question again, using only numbers the tools return. "
    "If the tools do not have it, say it was not found."
)
LOOKED_UP = "[Looked up: {documents}]"
# The notes code adds, wherever the model copies them into its answer.
_NOTES = re.compile(r"[ \t]*\[(?:Looked up|This question names):[^\]]*\]")


@dataclass
class ChatAnswer:
    answer: str
    model: str
    sources: list[dict[str, Any]] = field(default_factory=list)
    # Numbers in the answer that no tool returned (nor the question): the model may have
    # made them up. Shown with the answer so a person checks them.
    unverified_numbers: list[str] = field(default_factory=list)
    # The documents the tools read ({"id", "file"}), so a follow-up question can name them.
    documents: list[dict[str, str]] = field(default_factory=list)
    # Every transaction of the statement asked about, listed on the page under the answer
    # (read by code; never sent to the model). None when the question was not about rows.
    table: dict[str, Any] | None = None

    @property
    def history_note(self) -> str:
        """Kept with the answer in the conversation: which documents it was about."""
        if not self.documents:
            return ""
        named = ", ".join(f"{d['file']} (id {d['id']})" for d in self.documents[:5])
        return LOOKED_UP.format(documents=named)


def history_entry(answer: ChatAnswer) -> dict[str, str]:
    """The assistant turn to keep: the answer and, last, the documents it looked up."""
    note = answer.history_note
    if not note:
        return {"role": "assistant", "content": answer.answer}
    room = MAX_MESSAGE_CHARS - len(note) - 1
    return {"role": "assistant", "content": f"{answer.answer[:room]}\n{note}"}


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


_ISO_DATE = re.compile(r"(?<![\w-])(\d{4})-(\d{2})-(\d{2})(?![\w-])")
_MONTHS = {
    name: number
    for number, names in enumerate(
        [
            ("january", "jan"),
            ("february", "feb"),
            ("march", "mar"),
            ("april", "apr"),
            ("may",),
            ("june", "jun"),
            ("july", "jul"),
            ("august", "aug"),
            ("september", "sep", "sept"),
            ("october", "oct"),
            ("november", "nov"),
            ("december", "dec"),
        ],
        1,
    )
    for name in names
}
_MONTH = "|".join(sorted(_MONTHS, key=len, reverse=True))
_DAY = r"(\d{1,2})(?:st|nd|rd|th)?"
# "January 3, 2026", "Jan 3", "3 January 2026", "3rd Jan".
_WORD_DATES = (
    re.compile(rf"\b({_MONTH})\.?\s+{_DAY}\b(?:,?\s+(\d{{4}}))?", re.I),
    re.compile(rf"\b{_DAY}\s+({_MONTH})\b\.?(?:,?\s+(\d{{4}}))?", re.I),
)


def _dates(text: str) -> tuple[str, list[tuple[str, int | None, int, int]]]:
    """``text`` without its dates, and the dates: (as written, year or None, month, day)."""
    found: list[tuple[str, int | None, int, int]] = []

    def iso(match: re.Match[str]) -> str:
        year, month, day = (int(part) for part in match.groups())
        found.append((match.group(), year, month, day))
        return " "

    text = _ISO_DATE.sub(iso, text)
    for order, pattern in enumerate(_WORD_DATES):

        def worded(match: re.Match[str], order: int = order) -> str:
            month_word, day = (match.group(1), match.group(2))
            if order:
                day, month_word = month_word, day
            year = match.group(3)
            found.append(
                (
                    match.group(),
                    int(year) if year else None,
                    _MONTHS[month_word.lower()],
                    int(day),
                )
            )
            return " "

        text = pattern.sub(worded, text)
    return text, found


def unverified_numbers(answer: str, *seen: str) -> list[str]:
    """Numbers and dates in ``answer`` that appear in none of the ``seen`` texts.

    Numbers are compared as values ("1,012.5" and "1012.50" are the same). Dates are
    compared as whole dates: a date's day or month is not proof of a count (the "03" of
    "2026-01-03" once let a made-up "3 transactions" pass); its year is.
    """
    known: set[Decimal] = set()
    days: set[tuple[int | None, int, int]] = set()
    for text in seen:
        rest, dates = _dates(_UUID.sub(" ", text))
        known |= {abs(value) for value in _numbers(rest)}
        for _, year, month, day in dates:
            days |= {(year, month, day), (None, month, day)}
            if year is not None:
                known.add(Decimal(year))
    rest, dates = _dates(_UUID.sub(" ", answer))
    unknown = [written for written, *day in dates if tuple(day) not in days]
    return unknown + [token for value, token in _numbers(rest).items() if abs(value) not in known]


# ------------------------------------------------------------------------ the tools

_DATE_ARG: dict[str, Any] = {"type": "string", "description": "YYYY-MM-DD"}
_DOCUMENT_ARG: dict[str, Any] = {
    "type": "string",
    "description": "The document id from list_documents (or an earlier [Looked up] note), "
    "or its file name.",
}
GROUPS = ("description", "month", "day", "card", "document")
SORTS = ("date", "largest", "smallest")


def _tool(name: str, description: str, properties: dict[str, Any], *required: str) -> Any:
    parameters: dict[str, Any] = {"type": "object", "properties": properties}
    if required:
        parameters["required"] = list(required)
    return {
        "type": "function",
        "function": {"name": name, "description": description, "parameters": parameters},
    }


TOOLS: list[dict[str, Any]] = [
    _tool(
        "list_documents",
        "Find the user's documents. Returns id, file name, type, review status, institution "
        "or vendor and statement period (or invoice date) of each, newest first, with the "
        "number of documents by type and by review status.",
        {
            "search": {
                "type": "string",
                "description": "Words from the file name or the bank / vendor name.",
            },
            "doc_type": {
                "type": "string",
                "enum": [t for t in DocType.values if t != DocType.AUTO],
            },
            "status": {"type": "string", "enum": list(DocumentStatus.values)},
            "date_from": {**_DATE_ARG, "description": "Period or invoice date from, YYYY-MM-DD"},
            "date_to": {**_DATE_ARG, "description": "Period or invoice date to, YYYY-MM-DD"},
        },
    ),
    _tool(
        "document_facts",
        "Everything known about one document. Statements: institution, account, period, "
        "opening and closing balance, number of transactions, total debits and credits, "
        "largest debit and credit, first and last transaction date. Bank: lowest and "
        "highest balance, printed totals. Credit cards: statement and due date, credit "
        "limit, available credit, minimum payment, printed payments, purchases, interest, "
        "fees and cash advances, totals per card. Receipts and invoices: vendor, number, "
        "dates, subtotal, GST, HST, PST, total, payment method, line items. Open review "
        "issues.",
        {"document": _DOCUMENT_ARG},
        "document",
    ),
    _tool(
        "find_transactions",
        "Transactions of one document, or of all the user's statements when no document is "
        "given, with count, totals, largest, smallest and average. Filter by words in the "
        "description, debit or credit, dates, amounts and card. sort: date, largest or "
        "smallest. group_by: description (merchant), month, day, card or document, for "
        "totals per group.",
        {
            "document": _DOCUMENT_ARG,
            "text": {"type": "string", "description": "Words in the description."},
            "kind": {"type": "string", "enum": ["debit", "credit"]},
            "date_from": _DATE_ARG,
            "date_to": _DATE_ARG,
            "min_amount": {"type": "number"},
            "max_amount": {"type": "number"},
            "card_last4": {"type": "string", "description": "Last 4 digits of the card."},
            "doc_type": {
                "type": "string",
                "enum": [DocType.BANK_STATEMENT.value, DocType.CREDIT_CARD_STATEMENT.value],
            },
            "sort": {"type": "string", "enum": list(SORTS)},
            "group_by": {"type": "string", "enum": list(GROUPS)},
        },
    ),
    _tool(
        "receipt_totals",
        "Receipts and invoices added up: count, total, subtotal, GST, HST and PST, over all "
        "of them or filtered by vendor, type and invoice date; group_by vendor or month.",
        {
            "vendor": {"type": "string", "description": "Words of the vendor name."},
            "doc_type": {"type": "string", "enum": [DocType.RECEIPT.value, DocType.INVOICE.value]},
            "date_from": _DATE_ARG,
            "date_to": _DATE_ARG,
            "group_by": {"type": "string", "enum": ["vendor", "month"]},
        },
    ),
    _tool(
        "balance_on_date",
        "A bank statement's balance at the end of a day: the last printed balance on or "
        "before that date (the opening balance before the first transaction).",
        {"document": _DOCUMENT_ARG, "date": _DATE_ARG},
        "document",
        "date",
    ),
]


class ToolError(Exception):
    """A tool could not do what was asked; its message goes back to the model."""


def _latest_results(documents: QuerySet[Document]) -> QuerySet[ExtractionResult]:
    latest = ExtractionResult.objects.filter(document=OuterRef("document")).order_by("-version")
    return ExtractionResult.objects.filter(
        document__in=documents, pk=Subquery(latest.values("pk")[:1])
    )


def _of_type(documents: QuerySet[Document], *types: str) -> QuerySet[Document]:
    """Documents whose type (the user's choice, or the detected one) is one of ``types``."""
    return documents.filter(
        Q(doc_type__in=types) | Q(doc_type=DocType.AUTO, detected_doc_type__in=types)
    )


def _type_label(document: Document) -> str:
    return str(dict(DocType.choices).get(document.effective_doc_type, document.doc_type))


def _fields(result: ExtractionResult | None) -> dict[str, str]:
    if result is None:
        return {}
    rows = ExtractedField.objects.filter(result=result)
    return {f.key: f.normalized_value or f.value for f in rows if (f.normalized_value or f.value)}


def _ref(document: Document) -> dict[str, str]:
    return {"id": str(document.pk), "file": document.original_filename}


def _brief(document: Document, fields: Mapping[str, str]) -> dict[str, Any]:
    return {
        **_ref(document),
        "type": _type_label(document),
        "review_status": document.get_status_display(),
        "uploaded": document.created_at.date().isoformat(),
        "institution": fields.get("institution_name") or fields.get("vendor_name"),
        "period_start": fields.get("statement_period_start"),
        "period_end": fields.get("statement_period_end") or fields.get("invoice_date"),
    }


NAME_KEYS = ("institution_name", "vendor_name")
DATE_FIELD_KEYS = ("statement_period_start", "statement_period_end", "invoice_date")
# Words that name no particular document ("the RBC statement", "my_visa.pdf").
GENERIC_WORDS = frozenset(
    {"the", "my", "of", "for", "a", "an", "statement", "statements", "document", "documents"}
    | {"file", "pdf", "account", "ki", "ka", "ke", "wali", "wala"}
)


def search_words(text: str) -> list[str]:
    """Words to look for: split at spaces, "_" and "-", without the generic ones."""
    words = re.findall(r"[^\W_]+", str(text or "").lower())
    return [w for w in words if w not in GENERIC_WORDS and (len(w) > 1 or w.isdigit())]


def _named(documents: QuerySet[Document], text: str) -> QuerySet[Document]:
    """Documents whose file, bank or vendor name has every word of ``text``."""
    for word in search_words(text):
        named = ExtractedField.objects.filter(key__in=NAME_KEYS, value__icontains=word)
        documents = documents.filter(
            Q(original_filename__icontains=word) | Q(results__in=named.values("result"))
        )
    return documents.distinct()


def list_documents(
    user: Any,
    search: str = "",
    doc_type: str = "",
    status: str = "",
    date_from: str = "",
    date_to: str = "",
) -> Any:
    documents = access.visible_documents(user)
    if doc_type:
        documents = _of_type(documents, doc_type)
    if status:
        documents = documents.filter(status=status)
    if search and not _named(documents, search).exists():
        loose = [m["id"] for m in match_documents(user, search)]
        documents = documents.filter(pk__in=loose)
    else:
        documents = _named(documents, search)
    start, end = _date(date_from, "date_from"), _date(date_to, "date_to")
    if start or end:
        dated = ExtractedField.objects.filter(
            result__in=_latest_results(documents), key__in=DATE_FIELD_KEYS
        ).exclude(normalized_value="")
        if start:
            dated = dated.filter(normalized_value__gte=start.isoformat())
        if end:
            dated = dated.filter(normalized_value__lte=end.isoformat())
        documents = documents.filter(results__in=dated.values("result")).distinct()
    limit = int(intake_settings.CHAT_MAX_ROWS)
    everything = list(documents.order_by("-created_at"))
    page = everything[:limit]
    fields = _fields_of(page)
    found = [_brief(document, fields.get(document.pk, {})) for document in page]
    by_type: dict[str, int] = {}
    by_status: dict[str, int] = {}
    for document in everything:
        by_type[_type_label(document)] = by_type.get(_type_label(document), 0) + 1
        label = document.get_status_display()
        by_status[label] = by_status.get(label, 0) + 1
    answer: dict[str, Any] = {}
    if search and len(found) > 1 and len(best := closest(search, found)) == 1:
        answer["best_match"] = best[0]
    return {
        **answer,
        "count": len(everything),
        "shown": len(found),
        "by_type": by_type,
        "by_review_status": by_status,
        "documents": found,
    }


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


CARD_WORDS = frozenset({"visa", "mastercard", "card", "credit", "cc"})
# Short names people use, added to a document's name words when its name has the long one.
SHORT_NAMES = {
    "american express": "amex",
    "bank of montreal": "bmo",
    "royal bank": "rbc",
    "toronto dominion": "td",
    "td canada trust": "td",
    "canadian imperial": "cibc",
    "scotiabank": "scotia",
    "nova scotia": "scotia",
    "national bank": "nbc",
    "desjardins": "desjardins",
    "tangerine": "tangerine",
}
BANK_WORDS = frozenset({"bank", "chequing", "checking", "savings", "account", "statement"})


def _stem(name: str) -> str:
    return re.sub(r"\.[a-z0-9]{2,4}$", "", str(name or "").lower()).strip()


def closest(reference: str, matches: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Of several documents the words match, the ones meant most exactly.

    "RBC statement" matches both "RBC statement.pdf" and "RBC Visa.pdf" once the generic
    word "statement" is left out of the search. In order: the file name itself; every word
    (generic ones too) in the file name; a card word ("visa") or bank word ("statement",
    "chequing") choosing the type. Each step is used only if it leaves at least one.
    """
    words = set(re.findall(r"[^\W_]+", reference.lower()))
    steps: list[Callable[[dict[str, Any]], bool]] = [
        lambda m: _stem(m["file"]) == _stem(reference),
        lambda m: words <= set(re.findall(r"[^\W_]+", _stem(m["file"]))),
    ]
    if words & CARD_WORDS:
        steps.append(lambda m: m["type"] == DocType.CREDIT_CARD_STATEMENT.label)
    elif words & BANK_WORDS:
        steps.append(lambda m: m["type"] == DocType.BANK_STATEMENT.label)
    for step in steps:
        narrowed = [m for m in matches if step(m)]
        if narrowed:
            matches = narrowed
        if len(matches) == 1:
            break
    return matches


def _resolve(user: Any, reference: str) -> Document:
    """The one document the model means: an id, or words of its file or bank name."""
    reference = str(reference or "").strip()
    if not reference:
        raise ToolError("No document was named. Use list_documents to find its id.")
    documents = access.visible_documents(user)
    if match := _UUID.search(reference):
        document = documents.filter(pk=uuid.UUID(match.group())).first()
        if document is not None:
            return document
    matches = match_documents(user, reference)
    if not matches:
        known = "; ".join(f"{b['id']} ({b['file']}, {b['type']})" for b in catalogue(user)[:10])
        raise ToolError(
            f"No document matches '{reference[:80]}'. The user's documents: {known or 'none'}."
        )
    if len(matches) == 1:
        return documents.get(pk=matches[0]["id"])
    raise ToolError(
        "Several documents match; ask which one, or use an id: "
        + "; ".join(f"{m['id']} ({m['file']}, {m['period_end'] or m['uploaded']})" for m in matches)
    )


# How many documents the name search looks through (newest first).
MATCH_LIMIT = 500


def _candidates(user: Any) -> list[dict[str, Any]]:
    """Brief facts of the user's newest documents, newest first."""
    page = list(access.visible_documents(user).order_by("-created_at")[:MATCH_LIMIT])
    fields = _fields_of(page)
    return [_brief(document, fields.get(document.pk, {})) for document in page]


def catalogue(user: Any) -> list[dict[str, Any]]:
    return _candidates(user)[: int(intake_settings.CHAT_MAX_ROWS)]


def _name_words(brief: Mapping[str, Any]) -> set[str]:
    name = f"{_stem(brief['file'])} {brief['institution'] or ''}".lower()
    words = set(re.findall(r"[^\W_]+", name))
    joined = " ".join(re.findall(r"[^\W_]+", name))
    return words | {short for long, short in SHORT_NAMES.items() if long in joined}


def _type_matches(word: str, brief: Mapping[str, Any]) -> bool:
    if word in CARD_WORDS:
        return bool(brief["type"] == DocType.CREDIT_CARD_STATEMENT.label)
    if word in BANK_WORDS:
        return bool(brief["type"] == DocType.BANK_STATEMENT.label)
    return False


def match_documents(
    user: Any, text: str, candidates: list[dict[str, Any]] | None = None
) -> list[dict[str, Any]]:
    """The documents ``text`` names best, by the words of their file and bank / vendor
    names; empty when no name word is in it.

    Forgiving on purpose: the model writes "bmo cc statement 2026-11" for "BMO CC", so a
    word that is in no name (a date it added) does not rule a document out. Each name word
    found counts 2, a type word that fits ("cc", "visa"; "chequing", "bank") 1; the
    highest score wins, and ties go to ``closest``.
    """
    words = set(search_words(text)) | (set(re.findall(r"[^\W_]+", text.lower())) & CARD_WORDS)
    words |= set(re.findall(r"[^\W_]+", text.lower())) & BANK_WORDS
    if words & CARD_WORDS:
        words -= BANK_WORDS  # "BMO CC statement" is a card statement
    if not words:
        return []
    scored = []
    for brief in candidates if candidates is not None else _candidates(user):
        names = _name_words(brief)
        # "bank", "card" in a name ("Lakeshore Savings Bank") say little: type words
        # count only towards the type.
        hits = sum(2 for w in words if w in names and w not in CARD_WORDS | BANK_WORDS)
        if not hits and _stem(brief["file"]) not in text.lower():
            continue
        if _stem(brief["file"]) in text.lower():
            hits += 10
        hits += sum(1 for w in words if _type_matches(w, brief))
        scored.append((hits, brief))
    if not scored:
        return []
    best = max(score for score, _ in scored)
    return closest(text, [brief for score, brief in scored if score == best])


def _money(value: Decimal) -> str:
    return f"{value.quantize(CENT, rounding=ROUND_HALF_UP)}"


def _sum(lines: Sequence[ExtractedLine], key: str) -> tuple[int, Decimal]:
    values = [getattr(line, key) for line in lines if getattr(line, key)]
    return len(values), sum(values, Decimal("0"))


def _size(line: ExtractedLine) -> Decimal:
    return line.debit or line.credit or abs(line.amount or Decimal("0"))


def _row(line: ExtractedLine, with_file: bool = False) -> dict[str, Any]:
    row: dict[str, Any] = {
        "date": line.date.isoformat() if line.date else None,
        "description": line.description[:120],
        "debit": _money(line.debit) if line.debit else None,
        "credit": _money(line.credit) if line.credit else None,
    }
    if line.debit is None and line.credit is None and line.amount is not None:
        row["amount"] = _money(line.amount)
    if line.balance is not None:
        row["balance"] = _money(line.balance)
    if line.card_last4:
        row["card"] = line.card_last4
    if with_file:
        row["file"] = line.result.document.original_filename
    return row


def _totals(lines: Sequence[ExtractedLine]) -> dict[str, Any]:
    debits, debit_total = _sum(lines, "debit")
    credits, credit_total = _sum(lines, "credit")
    return {
        "count": len(lines),
        "debit_count": debits,
        "total_debits": _money(debit_total),
        "credit_count": credits,
        "total_credits": _money(credit_total),
    }


def _extremes(lines: Sequence[ExtractedLine], key: str) -> dict[str, Any]:
    """The largest, smallest and average of one side (debit or credit)."""
    side = [line for line in lines if getattr(line, key)]
    if not side:
        return {}
    biggest = max(side, key=lambda line: getattr(line, key))
    smallest = min(side, key=lambda line: getattr(line, key))
    total = sum((getattr(line, key) for line in side), Decimal("0"))
    return {
        f"largest_{key}": _row(biggest),
        f"smallest_{key}": _row(smallest),
        f"average_{key}": _money(total / len(side)),
    }


# Printed card summary values worth repeating (the statement prints them, code checked them).
CARD_SUMMARY_KEYS = (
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


def _printed(summary: Mapping[str, Any], keys: Sequence[str]) -> dict[str, str]:
    found = {}
    for key in keys:
        value = parsing.parse_printed_amount(summary.get(key))
        if value is not None:
            found[key] = _money(value)
    return found


def _statement_facts(
    document: Document, result: ExtractionResult, fields: Mapping[str, str], lines: list[Any]
) -> dict[str, Any]:
    facts: dict[str, Any] = {k: v for k, v in _totals(lines).items() if k != "count"}
    facts |= _extremes(lines, "debit") | _extremes(lines, "credit")
    for key in ("smallest_debit", "smallest_credit", "average_debit", "average_credit"):
        facts.pop(key, None)
    dates = [line.date for line in lines if line.date]
    if dates:
        facts["first_transaction_date"] = min(dates).isoformat()
        facts["last_transaction_date"] = max(dates).isoformat()
    data = result.structured_data or {}
    if document.effective_doc_type == DocType.BANK_STATEMENT:
        balances = [line for line in lines if line.balance is not None]
        if balances:
            low = min(balances, key=lambda line: line.balance)
            high = max(balances, key=lambda line: line.balance)
            facts["lowest_balance"] = {"balance": _money(low.balance), "date": _row(low)["date"]}
            facts["highest_balance"] = {
                "balance": _money(high.balance),
                "date": _row(high)["date"],
            }
        printed = (data.get("bank") or {}).get("printed_totals") or {}
        if printed:
            facts["printed_totals"] = {k: str(v) for k, v in printed.items() if v is not None}
        return facts
    summary = data.get("summary") or {}
    if printed_summary := _printed(summary, CARD_SUMMARY_KEYS):
        facts["printed_summary"] = printed_summary
    limit, closing = _decimal(fields.get("credit_limit")), _decimal(fields.get("closing_balance"))
    if "available_credit" not in fields and limit is not None and closing is not None:
        facts["available_credit_calculated"] = _money(limit - closing)
        facts["available_credit_note"] = "credit limit minus closing balance; not printed"
    cards = sorted({line.card_last4 for line in lines if line.card_last4})
    if len(cards) > 1:
        facts["per_card"] = {
            card: _totals([line for line in lines if line.card_last4 == card]) for card in cards
        }
    return facts


def _receipt_facts(fields: Mapping[str, str], lines: list[Any]) -> dict[str, Any]:
    facts: dict[str, Any] = {}
    taxes = [_decimal(fields.get(key)) for key in ("gst", "hst", "pst")]
    if any(tax is not None for tax in taxes):
        facts["total_tax"] = _money(sum((t for t in taxes if t is not None), Decimal("0")))
    limit = int(intake_settings.CHAT_MAX_ROWS)
    items = []
    for line in lines[:limit]:
        item = {"description": line.description[:120]}
        for key in ("amount", "tax", "debit"):
            if (value := getattr(line, key)) is not None:
                item[key] = _money(value)
        quantity = (line.raw or {}).get("quantity")
        if quantity not in (None, ""):
            item["quantity"] = str(quantity)
        items.append(item)
    facts["line_items"] = items
    return facts


def document_facts(user: Any, document: str = "") -> Any:
    found = _resolve(user, document)
    result = found.latest_result()
    if result is None:
        return {**_brief(found, {}), "note": "Not read yet: no extraction result."}
    fields = _fields(result)
    lines = list(ExtractedLine.objects.filter(result=result).order_by("line_no"))
    facts: dict[str, Any] = _brief(found, fields)
    facts["values"] = {k: v for k, v in fields.items() if k not in ("institution_name",)}
    facts["transactions" if _is_statement(found) else "line_item_count"] = len(lines)
    if _is_statement(found):
        facts |= _statement_facts(found, result, fields, lines)
    else:
        facts |= _receipt_facts(fields, lines)
    issues = ValidationIssue.objects.filter(result=result, resolved=False)
    facts["open_review_issues"] = issues.count()
    if facts["open_review_issues"]:
        facts["review_issues"] = [issue.message[:200] for issue in issues[:5]]
    if found.status != DocumentStatus.APPROVED:
        facts["note"] = "Not approved yet: a reviewer may still correct these figures."
    return facts


def _is_statement(document: Document) -> bool:
    return document.effective_doc_type in STATEMENT_TYPES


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


def _merchant(description: str) -> str:
    """A description without its numbers and branch details: "TIM HORTONS #1234 TORONTO
    ON" and "TIM HORTONS #77 OTTAWA" both become "TIM HORTONS"."""
    words = re.findall(r"[A-Za-z&']+", description.upper())
    return " ".join(words[:2]) or "(no description)"


def _group_key(line: ExtractedLine, group_by: str) -> str:
    if group_by == "description":
        return _merchant(line.description)
    if group_by == "month":
        return line.date.strftime("%Y-%m") if line.date else "(no date)"
    if group_by == "day":
        return line.date.isoformat() if line.date else "(no date)"
    if group_by == "card":
        return line.card_last4 or "(no card)"
    return line.result.document.original_filename


def _groups(lines: Sequence[ExtractedLine], group_by: str) -> list[dict[str, Any]]:
    grouped: dict[str, list[ExtractedLine]] = {}
    for line in lines:
        grouped.setdefault(_group_key(line, group_by), []).append(line)
    rows = [{group_by: key, **_totals(members)} for key, members in grouped.items()]
    if group_by in ("month", "day"):
        rows.sort(key=lambda row: row[group_by])
    else:
        rows.sort(key=lambda row: -(Decimal(row["total_debits"]) + Decimal(row["total_credits"])))
    return rows


def find_transactions(
    user: Any,
    document: str = "",
    text: str = "",
    kind: str = "",
    date_from: str = "",
    date_to: str = "",
    min_amount: Any = None,
    max_amount: Any = None,
    card_last4: str = "",
    doc_type: str = "",
    sort: str = "date",
    group_by: str = "",
    row_limit: int | None = None,
) -> Any:
    """``row_limit`` (not offered to the model): rows to list, CHAT_MAX_ROWS by default."""
    if text and not document:
        # Small models put the document's name in "text" ("RBC statement"): when no
        # description has those words but a document is named by them, use it.
        in_descriptions = ExtractedLine.objects.filter(
            result__in=_latest_results(access.visible_documents(user))
        )
        for word in str(text).split():
            in_descriptions = in_descriptions.filter(description__icontains=word)
        named_by_text = match_documents(user, text)
        if not in_descriptions.exists() and len(named_by_text) == 1:
            document, text = named_by_text[0]["id"], ""
    documents = access.visible_documents(user)
    named = None
    if document:
        named = _resolve(user, document)
        documents = documents.filter(pk=named.pk)
    else:
        documents = _of_type(documents, *([doc_type] if doc_type else STATEMENT_TYPES))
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
    if card := re.sub(r"\D", "", str(card_last4 or ""))[-4:]:
        lines = lines.filter(card_last4=card)
    low, high = _decimal(min_amount), _decimal(max_amount)
    found = list(lines.order_by("result__document__created_at", "result", "line_no"))
    found = [
        x for x in found if (low is None or _size(x) >= low) and (high is None or _size(x) <= high)
    ]
    if sort == "largest":
        found.sort(key=_size, reverse=True)
    elif sort == "smallest":
        found.sort(key=_size)
    limit = int(row_limit or intake_settings.CHAT_MAX_ROWS)
    answer: dict[str, Any] = {}
    if named is not None:
        answer["document"] = _ref(named)
    answer |= _totals(found) | _extremes(found, "debit") | _extremes(found, "credit")
    if group_by in GROUPS:
        groups = _groups(found, group_by)
        answer |= {"groups": len(groups), "by_" + group_by: groups[:limit]}
    if group_by not in GROUPS or len(found) <= limit:
        with_file = named is None
        rows = [_row(line, with_file) for line in found[:limit]]
        answer |= {"shown": len(rows), "transactions": rows}
    return answer


def receipt_totals(
    user: Any,
    vendor: str = "",
    doc_type: str = "",
    date_from: str = "",
    date_to: str = "",
    group_by: str = "",
) -> Any:
    types = [doc_type] if doc_type else [DocType.RECEIPT, DocType.INVOICE]
    documents = list(_named(_of_type(access.visible_documents(user), *types), vendor))
    fields = _fields_of(documents)
    start, end = _date(date_from, "date_from"), _date(date_to, "date_to")
    chosen = []
    for document in documents:
        values = fields.get(document.pk, {})
        day = values.get("invoice_date", "")
        if (start and not day >= start.isoformat()) or (end and not day[:10] <= end.isoformat()):
            continue
        chosen.append((document, values))

    def add_up(members: Sequence[tuple[Document, Mapping[str, str]]]) -> dict[str, Any]:
        sums: dict[str, Any] = {"count": len(members)}
        for key in ("total", "subtotal", "gst", "hst", "pst"):
            amounts = [_decimal(values.get(key)) for _, values in members]
            present = [a for a in amounts if a is not None]
            if present:
                sums[key] = _money(sum(present, Decimal("0")))
        sums["without_total"] = sum(1 for _, values in members if not values.get("total"))
        sums["not_approved"] = sum(1 for d, _ in members if d.status != DocumentStatus.APPROVED)
        return sums

    answer: dict[str, Any] = add_up(chosen)
    limit = int(intake_settings.CHAT_MAX_ROWS)
    if group_by in ("vendor", "month"):
        grouped: dict[str, list[tuple[Document, Mapping[str, str]]]] = {}
        for document, values in chosen:
            if group_by == "vendor":
                key = values.get("vendor_name") or "(no vendor)"
            else:
                key = values.get("invoice_date", "")[:7] or "(no date)"
            grouped.setdefault(key, []).append((document, values))
        answer["by_" + group_by] = [
            {group_by: key, **add_up(members)} for key, members in sorted(grouped.items())
        ][:limit]
    answer["documents"] = [
        {
            **_ref(document),
            "vendor": values.get("vendor_name"),
            "date": values.get("invoice_date"),
            "total": values.get("total"),
        }
        for document, values in chosen[:limit]
    ]
    return answer


def balance_on_date(user: Any, document: str = "", date: str = "") -> Any:
    found = _resolve(user, document)
    day = _date(date, "date")
    if day is None:
        raise ToolError("Give the date as YYYY-MM-DD.")
    if found.effective_doc_type != DocType.BANK_STATEMENT:
        raise ToolError("Balances by day are kept for bank statements only.")
    result = found.latest_result()
    if result is None:
        raise ToolError("This document has not been read yet.")
    fields = _fields(result)
    answer: dict[str, Any] = {"document": _ref(found), "date": day.isoformat()}
    period = (fields.get("statement_period_start"), fields.get("statement_period_end"))
    if (period[0] and day.isoformat() < period[0]) or (period[1] and day.isoformat() > period[1]):
        answer["note"] = f"The date is outside the statement period {period[0]} to {period[1]}."
    rows = ExtractedLine.objects.filter(result=result, balance__isnull=False, date__lte=day)
    last = rows.order_by("-date", "-line_no").first()
    if last is not None:
        answer |= {"balance": _money(last.balance), "as_printed_on": last.date.isoformat()}
    elif fields.get("opening_balance"):
        answer |= {"balance": fields["opening_balance"], "as_printed_on": "opening balance"}
    else:
        answer["error"] = "No balance is printed on or before that date."
    return answer


RUNNERS: dict[str, Callable[..., Any]] = {
    "list_documents": list_documents,
    "document_facts": document_facts,
    "find_transactions": find_transactions,
    "receipt_totals": receipt_totals,
    "balance_on_date": balance_on_date,
}


# Names small models give arguments instead of ours (seen: "file" for "document").
ARGUMENT_ALIASES = {
    "document": (
        "file",
        "file_name",
        "filename",
        "document_id",
        "doc_id",
        "id",
        "name",
        "statement",
        "document_name",
    ),
    "text": ("description", "merchant", "keyword", "query"),
    "kind": ("type_of_transaction", "transaction_type"),
}
VALUE_ALIASES = {
    "group_by": {"merchant": "description", "vendor": "description", "payee": "description"},
    "kind": {"withdrawal": "debit", "deposit": "credit", "purchase": "debit", "payment": "credit"},
    "sort": {"biggest": "largest", "highest": "largest", "lowest": "smallest", "date_asc": "date"},
}


def run_tool(
    user: Any, call: ToolCall, default_document: str = "", row_limit: int | None = None
) -> Any:
    """The tool's result, or ``{"error": ...}`` for the model to read.

    Small models get the arguments slightly wrong, so: an argument under another usual name
    ("file") is taken as ours; a choice under another usual word ("merchant") is mapped; an
    unknown argument or choice is dropped. ``default_document`` (the document code found
    named in the question) is used when the model leaves the document out: without it a
    question about one statement was answered over all of them.
    """
    runner = RUNNERS.get(call.name)
    if runner is None:
        return {"error": f"There is no tool called {call.name[:40]}."}
    spec = next(t["function"] for t in TOOLS if t["function"]["name"] == call.name)
    allowed = spec["parameters"]["properties"]
    given = dict(call.arguments)
    for ours, others in ARGUMENT_ALIASES.items():
        if ours in allowed and given.get(ours) in (None, ""):
            alias = next((name for name in others if given.get(name) not in (None, "")), None)
            if alias is not None and alias not in allowed:
                given[ours] = given[alias]
    arguments = {}
    for key, value in given.items():
        if key not in allowed or value in (None, ""):
            continue
        options = allowed[key].get("enum")
        if options is not None:
            value = VALUE_ALIASES.get(key, {}).get(str(value).lower(), value)
            if value not in options:
                continue  # a made-up choice is ignored rather than failing the question
        arguments[key] = value
    if default_document and "document" in allowed and not arguments.get("document"):
        arguments["document"] = default_document
    if row_limit and call.name == "find_transactions":
        arguments["row_limit"] = row_limit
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


def _listing(briefs: Sequence[Mapping[str, Any]], total: int) -> str:
    """The user's documents for the system prompt, so the model passes ids, not guesses."""
    if not briefs:
        return "The user has no documents yet."
    lines = [
        f"The user's documents ({total}, newest {len(briefs)} shown; "
        "pass the id as the document argument):"
    ]
    for b in briefs:
        period = " to ".join(p for p in (b["period_start"], b["period_end"]) if p)
        parts = [b["id"], b["file"], b["type"], b["institution"] or "", period, b["review_status"]]
        lines.append("- " + " | ".join(part for part in parts if part))
    return "\n".join(lines)


_NOTE_IDS = re.compile(r"\[Looked up: ([^\]]*)\]")
# A question with one of these words is about every document, not the last one.
ALL_WORDS = frozenset(
    {"all", "every", "each", "documents", "statements", "sab", "sare", "saare", "saari", "har"}
)


def _follow_up_document(question: str, turns: Sequence[Mapping[str, str]]) -> str:
    """The one document the last answer looked up, for a follow-up that names none."""
    if set(re.findall(r"[^\W_]+", question.lower())) & ALL_WORDS:
        return ""
    for turn in reversed(turns):
        if turn["role"] != "assistant":
            continue
        note = _NOTE_IDS.search(turn["content"])
        ids = _UUID.findall(note.group(1)) if note else []
        return ids[0] if len(ids) == 1 else ""
    return ""


def _look_up(user: Any, call: ToolCall, messages: list[dict[str, Any]], sources: list[Any]) -> None:
    """Run a tool for the model, as if it had asked for it."""
    result = run_tool(user, call)
    sources.append({"tool": call.name, "arguments": call.arguments, "result": result})
    messages.append(
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{"function": {"name": call.name, "arguments": call.arguments}}],
        }
    )
    messages.append({"role": "tool", "tool_name": call.name, "content": json.dumps(result)})


def _converse(
    user: Any,
    provider: ExtractionProvider,
    messages: list[dict[str, Any]],
    sources: list[Any],
    default_document: str = "",
) -> tuple[str, str]:
    """Let the model look things up until it answers: (reply text, model name)."""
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
            result = run_tool(user, call, default_document)
            sources.append({"tool": call.name, "arguments": call.arguments, "result": result})
            messages.append({"role": "tool", "tool_name": call.name, "content": json.dumps(result)})
    return _NOTES.sub("", reply_text).strip(), model


def looked_up(sources: Sequence[Mapping[str, Any]]) -> list[dict[str, str]]:
    """The documents the tools read, in order, each once."""
    found: dict[str, dict[str, str]] = {}
    for source in sources:
        result = source.get("result")
        if not isinstance(result, dict):
            continue
        candidates = [result, result.get("document")]
        listed = result.get("documents")
        if source.get("tool") == "list_documents" and isinstance(listed, list) and len(listed) == 1:
            candidates.append(listed[0])
        for item in candidates:
            if isinstance(item, dict) and item.get("id") and item.get("file"):
                found.setdefault(str(item["id"]), {"id": str(item["id"]), "file": item["file"]})
    return list(found.values())


def asks_for_transactions(question: str) -> bool:
    """Is the question about a statement's rows? Forgiving of typing slips
    ("trasaction", "transection") and Roman Urdu ("len den")."""
    text = question.lower()
    words = re.findall(r"[^\W_]+", text)
    return bool(
        any(w.startswith("tra") and ("tion" in w or "sion" in w) for w in words)
        or {"txn", "txns", "rows", "entries", "entry"} & set(words)
        or re.search(r"\b(len|lain)\s*-?\s*(den|dain)\b", text)
    )


TABLE_SIDES = (
    ("largest_debit", "Highest debit", "debit"),
    ("smallest_debit", "Lowest debit", "debit"),
    ("largest_credit", "Highest credit", "credit"),
    ("smallest_credit", "Lowest credit", "credit"),
)


def transaction_table(user: Any, sources: Sequence[Mapping[str, Any]]) -> dict[str, Any] | None:
    """Every row of the last one-statement transaction lookup, for the page.

    The lookup is run again with the same arguments and CHAT_TABLE_MAX_ROWS rows; the
    highest and lowest debit and credit are marked. None when nothing fits (no statement,
    grouped totals, no rows).
    """
    for source in reversed(sources):
        result = source.get("result")
        if source.get("tool") != "find_transactions" or not isinstance(result, dict):
            continue
        if "document" not in result or not result.get("count"):
            return None
        arguments = dict(source.get("arguments") or {})
        arguments.update(document=result["document"]["id"], group_by="")
        call = ToolCall("find_transactions", arguments)
        full = run_tool(user, call, row_limit=int(intake_settings.CHAT_TABLE_MAX_ROWS))
        if "transactions" not in full:
            return None
        rows = [dict(row) for row in full["transactions"]]
        highlights = []
        for key, label, side in TABLE_SIDES:
            if not (best := full.get(key)):
                continue
            highlights.append({"label": label, **best})
            for row in rows:
                if all(row.get(k) == best.get(k) for k in ("date", "description", side)):
                    row.setdefault("marks", []).append(label)
                    break
        return {
            "file": result["document"]["file"],
            "count": full["count"],
            "shown": len(rows),
            "total_debits": full["total_debits"],
            "total_credits": full["total_credits"],
            "highlights": highlights,
            "rows": rows,
        }
    return None


def ask(
    user: Any,
    question: str,
    history: Any = None,
    provider: ExtractionProvider | None = None,
) -> ChatAnswer:
    """Answer one question. Raises ProviderUnavailable / ExtractionError like extraction.

    Numbers in the answer must come from this question's tool results (or the question).
    Earlier answers do not count: a follow-up answered from memory was often wrong (or about
    another document), so the model is asked once to look the numbers up again.
    """
    if not intake_settings.CHAT_ENABLED:
        raise ExtractionError("Questions about documents are turned off (CHAT_ENABLED).")
    question = str(question or "").strip()[:MAX_MESSAGE_CHARS]
    if not question:
        raise ExtractionError("Type a question.")
    provider = provider or get_provider()
    candidates = _candidates(user)
    listing = _listing(candidates[: int(intake_settings.CHAT_MAX_ROWS)], len(candidates))
    system = SYSTEM_PROMPT.format(today=dt.date.today().isoformat()) + "\n\n" + listing
    turns = clean_history(history)
    named = match_documents(user, question, candidates)
    prompt = question
    if len(named) == 1:
        # Found by code, so the model need not guess the name or the id.
        prompt += f"\n[This question names: {named[0]['file']} (id {named[0]['id']})]"
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": system},
        *turns,
        {"role": "user", "content": prompt},
    ]
    sources: list[dict[str, Any]] = []
    started = time.monotonic()
    asked = [question, *(turn["content"] for turn in turns if turn["role"] == "user")]

    def check(text: str) -> list[str]:
        seen = json.dumps([source["result"] for source in sources])
        return unverified_numbers(text, seen, listing, *asked)

    default = named[0]["id"] if len(named) == 1 else _follow_up_document(question, turns)
    if default:
        # Seen with qwen2.5:7b: after the first answer the model copied the plain answers
        # in the history and stopped calling tools, making numbers up. When code knows the
        # document, it looks the facts up itself; the model only words the answer (and
        # can still call find_transactions for more).
        _look_up(user, ToolCall("document_facts", {"document": default}), messages, sources)
        if asks_for_transactions(question):
            call = ToolCall("find_transactions", {"document": default})
            _look_up(user, call, messages, sources)
    answer, model = _converse(user, provider, messages, sources, default)
    unverified = check(answer)
    corrected = False
    if unverified:
        corrected = True
        messages += [
            {"role": "assistant", "content": answer},
            {"role": "user", "content": CORRECTION.format(numbers=", ".join(unverified))},
        ]
        second, model = _converse(user, provider, messages, sources, default)
        if second:
            answer, unverified = second, check(second)
    logger.info(
        "document question answered",
        extra={
            "tools": [source["tool"] for source in sources],
            "corrected": corrected,
            "duration_ms": int((time.monotonic() - started) * 1000),
        },
    )
    answer = answer or NO_ANSWER
    table = transaction_table(user, sources) if asks_for_transactions(question) else None
    return ChatAnswer(answer, model, sources, unverified, looked_up(sources), table)
