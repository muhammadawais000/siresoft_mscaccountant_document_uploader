"""Same-value entries: the operator decides, the system never does (specification, section 8).

Found when a result is validated (``sync``), decided by a person (``decide``):

- within_document: the same transaction more than once in one statement: the same date,
  description, amount and side, and (bank statements) a printed balance that does not show
  two separate transactions. Equal amounts alone are not asked about.
- across_documents: an entry with the same amount and side as an entry of another document
  of the same client, within SAME_VALUE_DATE_WINDOW_DAYS. A receipt or invoice is one entry
  (its total); statement lines are entries each. Sides are compared as money out / money in.
- document_number: a receipt or invoice number that another document of the client has.
- same_file: the same file was uploaded before (its fingerprint, the SHA-256).

Nothing is deleted. An entry the operator does not keep is marked ``excluded_by_operator``:
left out of the totals, the checks, the journal entries and the exports, but still shown.
Only this document's entries can be excluded from its page; an entry of another document
is excluded on that document's page. Keeping only the other document's entry, when this
document is one receipt or invoice, marks this document a duplicate of it.

A document cannot be approved or exported while a decision is pending (``open_decisions``).
Every decision is written to the audit log and kept, also after it no longer applies.

Receipt and invoice item lines are not compared with each other: they are parts of one
total, not separate postings. Never put document content in log records.
"""

from __future__ import annotations

import logging
import re
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

from django.db import IntegrityError, transaction
from django.db.models import Max, Q
from django.utils import timezone

from document_intake.conf import intake_settings
from document_intake.exceptions import InvalidTransition
from document_intake.extraction.schemas import SALES_INVOICE, family
from document_intake.models import (
    AuditAction,
    DocType,
    Document,
    DocumentStatus,
    ExtractedField,
    ExtractedLine,
    ExtractionResult,
    SameValueChoice,
    SameValueDecision,
    SameValueKind,
    SameValueStatus,
)
from document_intake.validators import FieldInput, LineInput
from document_intake.validators.common import ZERO, money
from document_intake.validators.statement import check_balance_equation, check_running_balance

from . import audit

logger = logging.getLogger(__name__)

OUT, IN = "out", "in"
# Plain strings (enum members hash by name, so they do not find plain-string dict keys).
KEEP_A, KEEP_B = SameValueChoice.KEEP_A.value, SameValueChoice.KEEP_B.value
KEEP_BOTH, KEEP_SELECTED = SameValueChoice.KEEP_BOTH.value, SameValueChoice.KEEP_SELECTED.value
REVIEW_LATER = "review_later"
SIDE_WORDS = {OUT: "Debit (money out)", IN: "Credit (money in)"}
# Documents whose entries are "in the system" for the cross-document checks.
COMPARED_STATUSES = (
    DocumentStatus.NEEDS_REVIEW,
    DocumentStatus.NEEDS_CLARIFICATION,
    DocumentStatus.APPROVED,
    DocumentStatus.EXPORTED,
)


@dataclass
class Finding:
    kind: str
    amount: Decimal | None
    side: str
    entries: list[dict[str, Any]]
    strong: bool = False
    fingerprint: str = field(default="")

    def __post_init__(self) -> None:
        if not self.fingerprint:
            keys = ",".join(entry["key"] for entry in self.entries)
            self.fingerprint = f"{self.kind}|{self.side}|{self.amount}|{keys}"[:500]


# ------------------------------------------------------------------------ entries


def _doc_label(doc_type: str) -> str:
    return str(DocType(doc_type).label) if doc_type in DocType.values else "Document"


def line_side(debit: Decimal | None, credit: Decimal | None) -> tuple[str, Decimal] | None:
    """(out or in, amount) for a line with exactly one of debit and credit."""
    out, into = debit or ZERO, credit or ZERO
    if out > ZERO and into <= ZERO:
        return OUT, out
    if into > ZERO and out <= ZERO:
        return IN, into
    return None


def _line_entry(
    document: Document, doc_type: str, row: ExtractedLine, *, this: bool
) -> dict[str, Any] | None:
    found = line_side(row.debit, row.credit)
    if found is None:
        return None
    side, amount = found
    place = ", ".join(
        part
        for part in (
            "" if this else f"'{document.original_filename}'",
            f"page {row.page}" if row.page else "",
            f"line {row.line_no}",
        )
        if part
    )
    return {
        "key": f"L{row.line_no}" if this else f"O{row.pk}",
        "document_id": str(document.pk),
        "line_id": str(row.pk),
        "line_no": row.line_no,
        "page": row.page,
        "date": row.date.isoformat() if row.date else "",
        "description": row.description[:200],
        "amount": str(amount),
        "side": side,
        "reference": (row.transaction_number or row.auth_number)[:64],
        "source": f"{_doc_label(doc_type)}, {place}",
        "this_document": this,
    }


def _document_entry(
    document: Document, doc_type: str, fields: Mapping[str, FieldInput], *, this: bool
) -> dict[str, Any] | None:
    """A receipt or invoice as one entry: its total, money out (in for a sales invoice)."""
    total = money(fields, "total")
    if total is None or total == ZERO:
        return None
    side = OUT
    if doc_type == DocType.INVOICE:
        from .journal import invoice_direction

        direction, _ = invoice_direction(fields, document.company_name)
        side = IN if direction == SALES_INVOICE else OUT
    if total < ZERO:
        side = IN if side == OUT else OUT
    item = fields.get("invoice_date")
    when = item.parsed if item is not None and isinstance(item.parsed, date) else None
    number = fields.get("invoice_number")
    vendor = fields.get("vendor_name")
    return {
        "key": "D" if this else f"D{document.pk}",
        "document_id": str(document.pk),
        "line_id": "",
        "line_no": None,
        "page": None,
        "date": when.isoformat() if when else "",
        "description": (vendor.raw if vendor else "")[:200],
        "amount": str(abs(total)),
        "side": side,
        "reference": (number.raw if number else "")[:64],
        "source": f"{_doc_label(doc_type)} '{document.original_filename}'",
        "this_document": this,
    }


def _entries(
    document: Document,
    doc_type: str,
    fields: Mapping[str, FieldInput],
    rows: Sequence[ExtractedLine],
    *,
    this: bool,
) -> list[dict[str, Any]]:
    if family(doc_type) == "statement":
        found = (_line_entry(document, doc_type, row, this=this) for row in rows)
        return [entry for entry in found if entry is not None]
    entry = _document_entry(document, doc_type, fields, this=this)
    return [entry] if entry is not None else []


# ------------------------------------------------------------------------ finding


def _settings() -> tuple[bool, int, bool]:
    return (
        bool(intake_settings.SAME_VALUE_CHECK),
        int(intake_settings.SAME_VALUE_DATE_WINDOW_DAYS),
        bool(intake_settings.SAME_VALUE_OPPOSITE_SIDES),
    )


def _same_text(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip().upper()


def confirmed_by_balance(
    doc_type: str, fields: Mapping[str, FieldInput], rows: Sequence[ExtractedLine]
) -> set[int]:
    """Bank statement lines whose printed balance follows from the balance before them and
    their own amount: the bank printed them as separate transactions, so a row with the
    same date, description and amount is not a copy of them.

    As in the running-balance check, each row continues from the printed balance before
    it, so one misread balance does not spoil the rows after it."""
    if doc_type != DocType.BANK_STATEMENT:
        return set()  # card statements print no running balance
    expected = money(fields, "opening_balance")
    confirmed: set[int] = set()
    for row in sorted(rows, key=lambda item: item.line_no):
        found = line_side(row.debit, row.credit)
        move = None if found is None else (found[1] if found[0] == IN else -found[1])
        projected = expected + move if expected is not None and move is not None else None
        if row.balance is None:
            expected = projected
            continue
        if projected is not None and abs(projected - row.balance) <= Decimal("0.01"):
            confirmed.add(row.line_no)
        expected = row.balance
    return confirmed


def within_document(
    entries: Sequence[dict[str, Any]], opposite: bool, confirmed: AbstractSet[int] = frozenset()
) -> list[Finding]:
    """The same transaction more than once in one statement: the same date, description,
    amount and side (either side with SAME_VALUE_OPPOSITE_SIDES). Equal amounts alone are
    normal (two ATM withdrawals, monthly fees) and are not asked about. Rows whose printed
    balance shows that each is its own transaction (``confirmed``) are not asked about
    either: only a group with a row the balance does not confirm."""
    groups: dict[tuple[str, str, str, str], list[dict[str, Any]]] = defaultdict(list)
    for entry in entries:
        key = (
            "" if opposite else entry["side"],
            entry["amount"],
            entry["date"],
            _same_text(entry["description"]),
        )
        groups[key].append(entry)
    return [
        Finding(
            SameValueKind.WITHIN_DOCUMENT,
            Decimal(amount),
            side if side else _common_side(group),
            group,
        )
        for (side, amount, _, _), group in groups.items()
        if len(group) > 1 and any(int(entry["line_no"]) not in confirmed for entry in group)
    ]


def _common_side(entries: Sequence[dict[str, Any]]) -> str:
    sides = {entry["side"] for entry in entries}
    return sides.pop() if len(sides) == 1 else ""


def _scope(document: Document) -> Any:
    """The other documents of the same client (owner reference, else the uploader)."""
    others = Document.objects.exclude(pk=document.pk).filter(status__in=COMPARED_STATUSES)
    if document.owner_reference:
        return others.filter(owner_reference=document.owner_reference)
    return others.filter(uploaded_by_id=document.uploaded_by_id, owner_reference__isnull=True)


def _latest_results(documents: Any) -> list[ExtractionResult]:
    return list(
        ExtractionResult.objects.filter(document__in=documents)
        .order_by("document_id", "-version")
        .distinct("document_id")
        .select_related("document")
    )


def _fields_of(result_ids: Iterable[Any]) -> dict[Any, dict[str, FieldInput]]:
    from .validation import field_input

    found: dict[Any, dict[str, FieldInput]] = defaultdict(dict)
    keys = ("total", "invoice_date", "invoice_number", "vendor_name", "buyer_name", "direction")
    for row in ExtractedField.objects.filter(result_id__in=list(result_ids), key__in=keys):
        found[row.result_id][row.key] = field_input(row)
    return found


def _near(a: str, b: str, window: int) -> bool:
    if not a or not b:
        return False
    return abs(date.fromisoformat(a) - date.fromisoformat(b)) <= timedelta(days=window)


def _already_asked(result: ExtractionResult, this_entry: dict[str, Any], other: str) -> bool:
    """The other document already asks about this pair (it was checked after this one)."""
    this_id = this_entry["line_id"] or this_entry["document_id"]
    for decision in SameValueDecision.objects.filter(
        result=result, kind=SameValueKind.ACROSS_DOCUMENTS, active=True
    ):
        ids = {entry["line_id"] or entry["document_id"] for entry in decision.entries}
        if this_id in ids and other in ids:
            return True
    return False


def across_documents(
    document: Document, mine: Sequence[dict[str, Any]], window: int, opposite: bool
) -> list[Finding]:
    """This document's entries against the entries of the client's other documents."""
    if not mine:
        return []
    results = _latest_results(_scope(document).exclude(pk=document.duplicate_of_id or None))
    if not results:
        return []
    amounts = {Decimal(entry["amount"]) for entry in mine}
    theirs: list[tuple[ExtractionResult, dict[str, Any]]] = []
    statement_results = [r for r in results if family(r.document.effective_doc_type) == "statement"]
    by_id = {r.pk: r for r in results}
    rows = ExtractedLine.objects.filter(
        result_id__in=[r.pk for r in statement_results], excluded_by_operator=False
    ).filter(Q(debit__in=amounts) | Q(credit__in=amounts))
    for row in rows:
        result = by_id[row.result_id]
        entry = _line_entry(result.document, result.document.effective_doc_type, row, this=False)
        if entry is not None:
            theirs.append((result, entry))
    other_fields = _fields_of(r.pk for r in results if r not in statement_results)
    for result in results:
        if result in statement_results:
            continue
        entry = _document_entry(
            result.document, result.document.effective_doc_type, other_fields[result.pk], this=False
        )
        if entry is not None:
            theirs.append((result, entry))

    findings = []
    for entry in mine:
        matches = [
            (result, other)
            for result, other in theirs
            if other["amount"] == entry["amount"]
            and (opposite or other["side"] == entry["side"])
            and _near(other["date"], entry["date"], window)
        ]
        matches = [
            (result, other)
            for result, other in matches
            if not _already_asked(result, entry, other["line_id"] or other["document_id"])
        ]
        if matches:
            others = [other for _, other in matches][:20]
            findings.append(
                Finding(
                    SameValueKind.ACROSS_DOCUMENTS,
                    Decimal(entry["amount"]),
                    entry["side"],
                    [*others, entry],
                )
            )
    return findings


def _number(value: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", value.upper())


def same_number(
    document: Document, fields: Mapping[str, FieldInput], mine: Sequence[dict[str, Any]]
) -> list[Finding]:
    """A receipt or invoice number another document of the client has (same vendor when
    both vendors are known)."""
    from .journal import _words

    number = fields.get("invoice_number")
    if number is None or not _number(number.raw) or not mine:
        return []
    vendor = fields.get("vendor_name")
    results = _latest_results(_scope(document).exclude(pk=document.duplicate_of_id or None))
    results = [r for r in results if family(r.document.effective_doc_type) == "receipt_invoice"]
    other_fields = _fields_of(r.pk for r in results)
    findings = []
    for result in results:
        theirs = other_fields[result.pk]
        if _number(theirs["invoice_number"].raw if "invoice_number" in theirs else "") != _number(
            number.raw
        ):
            continue
        their_vendor = theirs["vendor_name"].raw if "vendor_name" in theirs else ""
        known = bool(vendor and vendor.raw.strip() and their_vendor.strip())
        if known and vendor is not None and _words(vendor.raw) != _words(their_vendor):
            continue
        other = _document_entry(
            result.document, result.document.effective_doc_type, theirs, this=False
        )
        if other is None:
            continue
        findings.append(
            Finding(
                SameValueKind.DOCUMENT_NUMBER,
                Decimal(mine[0]["amount"]),
                mine[0]["side"],
                [other, mine[0]],
                strong=True,
            )
        )
    return findings


def same_file(document: Document) -> list[Finding]:
    original = document.duplicate_of
    if original is None:
        return []
    entry = {
        "key": f"F{original.pk}",
        "document_id": str(original.pk),
        "line_id": "",
        "line_no": None,
        "page": None,
        "date": "",
        "description": "",
        "amount": "",
        "side": "",
        "reference": "",
        "source": f"{_doc_label(original.effective_doc_type)} '{original.original_filename}'",
        "this_document": False,
    }
    this = {
        **entry,
        "key": "F",
        "document_id": str(document.pk),
        "source": f"This file, '{document.original_filename}'",
        "this_document": True,
    }
    return [Finding(SameValueKind.SAME_FILE, None, "", [entry, this], strong=True)]


def find(
    result: ExtractionResult,
    fields: Mapping[str, FieldInput],
    rows: Sequence[ExtractedLine],
) -> list[Finding]:
    on, window, opposite = _settings()
    if not on:
        return []
    document = result.document
    doc_type = document.effective_doc_type
    mine = _entries(document, doc_type, fields, rows, this=True)
    findings = same_file(document)
    if family(doc_type) == "statement":
        confirmed = confirmed_by_balance(doc_type, fields, rows)
        findings += within_document(mine, opposite, confirmed)
    else:
        findings += same_number(document, fields, mine)
    findings += across_documents(document, mine, window, opposite)
    return findings


# ------------------------------------------------------------------------ storing


def _next_number() -> int:
    return int(SameValueDecision.objects.aggregate(top=Max("number"))["top"] or 0) + 1


def _create(result: ExtractionResult, finding: Finding) -> SameValueDecision:
    for _ in range(5):
        try:
            with transaction.atomic():
                return SameValueDecision.objects.create(
                    number=_next_number(),
                    document=result.document,
                    result=result,
                    kind=finding.kind,
                    fingerprint=finding.fingerprint,
                    strong=finding.strong,
                    amount=finding.amount,
                    side=finding.side,
                    entries=finding.entries,
                )
        except IntegrityError:  # another worker took the number: take the next one
            continue
    raise IntegrityError("Could not number a same-value decision.")


def sync(
    result: ExtractionResult, findings: Sequence[Finding], rows: Sequence[ExtractedLine]
) -> list[SameValueDecision]:
    """Keep one decision per finding: new findings get a pending decision, findings that
    no longer hold are set inactive (kept for audit). Then mark the excluded lines."""
    with transaction.atomic():
        current = {
            decision.fingerprint: decision
            for decision in result.same_value_decisions.filter(active=True)
        }
        wanted = {finding.fingerprint: finding for finding in findings}
        gone = [d.pk for key, d in current.items() if key not in wanted]
        if gone:
            SameValueDecision.objects.filter(pk__in=gone).update(active=False)
        for key, finding in wanted.items():
            if key in current:
                decision = current[key]
                if decision.entries != finding.entries:  # descriptions or dates edited
                    decision.entries = finding.entries
                    decision.save(update_fields=["entries", "updated_at"])
            else:
                current[key] = _create(result, finding)
        active = [current[key] for key in wanted]
        excluded = excluded_lines(active)
        changed = [row for row in rows if row.excluded_by_operator != (row.line_no in excluded)]
        for row in changed:
            row.excluded_by_operator = row.line_no in excluded
        if changed:
            ExtractedLine.objects.bulk_update(changed, ["excluded_by_operator"])
    return active


def excluded_lines(decisions: Iterable[SameValueDecision]) -> set[int]:
    """This document's line numbers that decided decisions exclude."""
    found: set[int] = set()
    for decision in decisions:
        if not decision.active or decision.status != SameValueStatus.DECIDED:
            continue
        for entry in decision.entries:
            if entry["key"] in decision.excluded and entry["this_document"] and entry["line_no"]:
                found.add(int(entry["line_no"]))
    return found


# ------------------------------------------------------------------------ reading


def decisions(result: ExtractionResult | None) -> list[SameValueDecision]:
    if result is None:
        return []
    return list(result.same_value_decisions.filter(active=True).order_by("number"))


def open_decisions(document: Document) -> list[SameValueDecision]:
    """Pending or held ("review later") decisions on the latest result: they block approval
    and export."""
    return [decision for decision in decisions(document.latest_result()) if decision.open]


def recheck(document: Document) -> None:
    """Check open questions again with the current rule (a question asked under an older
    rule, or about another document that changed since). Only while the document can be
    edited; does nothing without open questions."""
    from . import lifecycle
    from .validation import validate_result

    result = document.latest_result()
    if result is None or document.status not in lifecycle.EDITABLE:
        return
    if any(decision.open for decision in decisions(result)):
        validate_result(result)


def line_marks(found: Sequence[SameValueDecision]) -> dict[int, str]:
    """Line number -> "duplicate" (a possible copy of a row in this statement, pending),
    "ask" (another pending question) or "excluded" (by the operator)."""
    marks: dict[int, str] = {}
    for decision in found:
        for entry in decision.entries:
            if not entry["this_document"] or not entry["line_no"]:
                continue
            line_no = int(entry["line_no"])
            if decision.open:
                within = decision.kind == SameValueKind.WITHIN_DOCUMENT
                marks[line_no] = "duplicate" if within else marks.get(line_no, "ask")
            elif entry["key"] in decision.excluded:
                marks.setdefault(line_no, "excluded")
    return marks


def message(decision: SameValueDecision) -> str:
    """The sentence the prompt shows (section 8.3)."""
    if decision.kind == SameValueKind.SAME_FILE:
        return "This same file was uploaded before. Please choose which to keep."
    if decision.kind == SameValueKind.DOCUMENT_NUMBER:
        return (
            f"Another document has the same number ({decision.entries[-1]['reference']}): "
            "this is likely a duplicate. Please choose which to keep."
        )
    amount = f"{decision.amount:,.2f}" if decision.amount is not None else ""
    if decision.kind == SameValueKind.ACROSS_DOCUMENTS:
        return (
            f"An entry with the same value ({amount}) is already in another document. "
            "Please choose which to keep."
        )
    lines = [str(entry["line_no"]) for entry in decision.entries]
    listed = f"Lines {', '.join(lines[:-1])} and {lines[-1]}"
    balance = (
        ", and the balance does not show them as separate transactions"
        if decision.result.document.effective_doc_type == DocType.BANK_STATEMENT
        else ""
    )
    return (
        f"{listed} look like the same transaction: same date, description and amount "
        f"({amount}){balance}. Please choose which to keep."
    )


def kind_label(decision: SameValueDecision) -> str:
    if decision.kind == SameValueKind.WITHIN_DOCUMENT:
        return "Possible duplicate in this statement"
    return str(decision.get_kind_display())


def letters(decision: SameValueDecision) -> list[tuple[str, dict[str, Any]]]:
    """("A", entry), ("B", entry)..."""
    return [(_letter(i), entry) for i, entry in enumerate(decision.entries)]


def _letter(index: int) -> str:
    return chr(ord("A") + index) if index < 26 else str(index + 1)


# ------------------------------------------------------------------------ balance check


def _reconciles(
    result: ExtractionResult,
    fields: Mapping[str, FieldInput],
    lines: Sequence[LineInput],
    excluded: set[int],
) -> bool | None:
    """Whether the bank statement's balances still agree with ``excluded`` lines left out.
    None when it cannot be checked (no opening or closing balance)."""
    from .validation import rule_config

    if money(fields, "opening_balance") is None or money(fields, "closing_balance") is None:
        return None
    kept = [line for line in lines if line.line_no not in excluded]
    cfg = rule_config()
    issues = check_balance_equation(fields, kept, cfg, credit_card=False)
    issues += check_running_balance(fields, kept, cfg, credit_card=False)
    if any(issue.rule_code == "balance_unverified" for issue in issues):
        return None
    return not issues


def balance_outcomes(decision: SameValueDecision) -> dict[str, bool | None]:
    """For a bank statement's decision: whether the balances agree after each choice,
    "keep_a", "keep_b", "keep_both". Empty for other documents and decisions."""
    result = decision.result
    if result.document.effective_doc_type != DocType.BANK_STATEMENT:
        return {}
    mine = [entry for entry in decision.entries if entry["this_document"] and entry["line_no"]]
    if decision.kind != SameValueKind.WITHIN_DOCUMENT or len(mine) != 2:
        return {}
    from .validation import field_input, line_input

    fields = {row.key: field_input(row) for row in result.fields.all()}
    rows = list(result.lines.all())
    already = excluded_lines(d for d in decisions(result) if d.pk != decision.pk)
    lines = [line_input(row, DocType.BANK_STATEMENT) for row in rows]
    a, b = (int(entry["line_no"]) for entry in mine)
    return {
        KEEP_A: _reconciles(result, fields, lines, already | {b}),
        KEEP_B: _reconciles(result, fields, lines, already | {a}),
        KEEP_BOTH: _reconciles(result, fields, lines, already),
    }


def balance_note(outcomes: Mapping[str, bool | None]) -> str:
    """The sentence the prompt shows (section 8.4)."""
    if not outcomes or all(value is None for value in outcomes.values()):
        return ""
    both = outcomes.get(KEEP_BOTH)
    one = outcomes.get(KEEP_A) or outcomes.get(KEEP_B)
    if both and not one:
        return "The statement balance only matches when both rows are kept."
    if one and not both:
        return "The statement balance only matches when one of the two rows is kept."
    if both and one:
        return "The statement balance matches either way."
    return "The statement balance does not match with any of these choices."


def _balance_word(value: bool | None) -> str:
    return {True: "Reconciled", False: "Not reconciled", None: "Not checked"}[value]


# ------------------------------------------------------------------------ deciding


class DecisionError(InvalidTransition):
    """The choice is not possible for this decision."""


def choices_for(decision: SameValueDecision) -> list[tuple[str, str, bool]]:
    """(choice, label, allowed) for the prompt's buttons. Only this document's entries
    can be excluded here."""
    entries = decision.entries
    if len(entries) == 2:
        a_mine, b_mine = (bool(entry["this_document"]) for entry in entries)
        return [
            (KEEP_A, "Keep Entry A only", b_mine),
            (KEEP_B, "Keep Entry B only", a_mine),
            (KEEP_BOTH, "Keep both", True),
        ]
    return [(KEEP_SELECTED, "Keep the ticked entries", True)]


def decide(
    decision: SameValueDecision,
    actor: Any,
    choice: str,
    *,
    keep: Sequence[str] = (),
) -> SameValueDecision:
    """Record the operator's choice. ``choice`` is keep_a, keep_b, keep_both,
    keep_selected (with ``keep``: the entry keys to keep) or review_later."""
    from . import lifecycle
    from .validation import validate_result

    with transaction.atomic():
        decision = SameValueDecision.objects.select_for_update().get(pk=decision.pk)
        document = Document.objects.select_for_update().get(pk=decision.document_id)
        if document.status not in lifecycle.EDITABLE:
            raise DecisionError("The document can no longer be changed.")
        if not decision.active or decision.result_id != _latest_id(document):
            raise DecisionError("This question no longer applies. Reload the page.")
        keys = [entry["key"] for entry in decision.entries]
        mine = {entry["key"] for entry in decision.entries if entry["this_document"]}
        if choice == REVIEW_LATER:
            decision.status = SameValueStatus.REVIEW_LATER
            kept: list[str] = []
            excluded: list[str] = []
        else:
            kept = _kept(decision, choice, keep, keys)
            excluded = [key for key in keys if key not in kept]
            if any(key not in mine for key in excluded):
                raise DecisionError(
                    "An entry of another document can only be excluded on that document's page."
                )
            decision.status = SameValueStatus.DECIDED
        before = {"status": decision.status, "choice": decision.choice, "kept": decision.kept}
        decision.choice = "" if choice == REVIEW_LATER else choice
        decision.kept, decision.excluded = kept, excluded
        decision.decided_by, decision.decided_at = actor, timezone.now()
        outcomes = balance_outcomes(decision)
        decision.balance_check_after_choice = (
            _balance_word(outcomes.get(choice)) if outcomes and choice in outcomes else ""
        )
        decision.save()
        audit.record(
            AuditAction.SAME_VALUE,
            document,
            actor,
            decision_id=decision.decision_id,
            kind=decision.kind,
            entries_compared=[_entry_name(entry) for entry in decision.entries],
            amount=str(decision.amount) if decision.amount is not None else "",
            choice=choice,
            kept=kept,
            excluded=excluded,
            balance_check_after_choice=decision.balance_check_after_choice,
            before=before,
        )
        whole = [
            entry
            for entry in decision.entries
            if entry["key"] in excluded and entry["this_document"] and not entry["line_no"]
        ]
        validate_result(decision.result)
    logger.info(
        "same-value decision",
        extra={"document_id": str(document.pk), "decision": decision.decision_id},
    )
    if whole:
        # This receipt, invoice or file is the duplicate: it leaves the review queue.
        others = [entry for entry in decision.entries if not entry["this_document"]]
        original = Document.objects.filter(pk=others[0]["document_id"]).first() if others else None
        lifecycle.mark_duplicate(document, actor, of=original)
    return decision


def _kept(
    decision: SameValueDecision, choice: str, keep: Sequence[str], keys: list[str]
) -> list[str]:
    allowed = {item for item, _, ok in choices_for(decision) if ok}
    if choice not in allowed:
        raise DecisionError("That choice is not possible for these entries.")
    if choice == KEEP_A:
        return [keys[0]]
    if choice == KEEP_B:
        return [keys[1]]
    if choice == KEEP_BOTH:
        return list(keys)
    chosen = [key for key in keys if key in set(keep)]
    # Entries of other documents are always kept here.
    chosen = [
        key
        for key, entry in zip(keys, decision.entries, strict=True)
        if key in chosen or not entry["this_document"]
    ]
    if not chosen:
        raise DecisionError("Tick at least one entry to keep.")
    return chosen


def _latest_id(document: Document) -> Any:
    latest = document.latest_result()
    return latest.pk if latest is not None else None


def _entry_name(entry: Mapping[str, Any]) -> str:
    if entry["this_document"] and entry["line_no"]:
        return f"Line {entry['line_no']}"
    return str(entry["source"])
