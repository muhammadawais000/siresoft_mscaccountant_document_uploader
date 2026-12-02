"""How good a statement reading is, from measurable facts only, and a record of model calls.

The quality decides whether the model (Qwen through the configured provider) is asked to
help, and for which pages. Every status comes from checks a person can repeat on the
statement: rows found, dates and amounts readable, balances found, stretches between
printed balances that add up, printed totals that match. There is no invented confidence.

Pure Python: no Django models, no model calls. Never put statement content in log records.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from enum import StrEnum
from itertools import pairwise
from typing import Any

from .parsing import ParseError, parse_iso_date, parse_money

ZERO = Decimal("0.00")


class Quality(StrEnum):
    SUCCESS = "extraction_success"  # every check passed
    PARTIAL = "extraction_partial"  # something is missing or does not add up
    AMBIGUOUS = "extraction_ambiguous"  # complete and adds up, but some rows have two readings
    FAILED = "extraction_failed"  # no usable transactions


@dataclass(frozen=True)
class Problem:
    code: str
    message: str
    pages: tuple[int, ...] = ()
    ambiguous: bool = False  # an ambiguity, not a gap

    def as_dict(self) -> dict[str, Any]:
        return {"code": self.code, "message": self.message, "pages": list(self.pages)}


@dataclass(frozen=True)
class QualityReport:
    status: Quality
    problems: tuple[Problem, ...] = ()
    facts: Mapping[str, Any] = field(default_factory=dict)

    @property
    def pages(self) -> list[int]:
        """Pages a problem points at."""
        return sorted({page for problem in self.problems for page in problem.pages})

    @property
    def reliable(self) -> bool:
        return self.status == Quality.SUCCESS

    def as_dict(self) -> dict[str, Any]:
        return {
            "status": self.status.value,
            "problems": [problem.as_dict() for problem in self.problems],
            "facts": dict(self.facts),
        }


def _status(problems: Sequence[Problem], rows: int) -> Quality:
    if rows == 0:
        return Quality.FAILED
    if any(not problem.ambiguous for problem in problems):
        return Quality.PARTIAL
    if problems:
        return Quality.AMBIGUOUS
    return Quality.SUCCESS


def _money(value: Any) -> Decimal | None:
    try:
        return parse_money(value)
    except ParseError:
        return None


def _signed(row: Mapping[str, Any]) -> Decimal | None:
    """Credit minus debit; None when the row has neither."""
    debit, credit = _money(row.get("debit")), _money(row.get("credit"))
    if debit is None and credit is None:
        return None
    return (credit or ZERO) - (debit or ZERO)


def _date(value: Any) -> bool:
    try:
        return parse_iso_date(value) is not None
    except ParseError:
        return False


def _pages(rows: Iterable[Mapping[str, Any]]) -> tuple[int, ...]:
    return tuple(sorted({row["page"] for row in rows if isinstance(row.get("page"), int)}))


def assess_bank(
    data: Mapping[str, Any], unread_lines: Mapping[int, int] | None = None
) -> QualityReport:
    """Checks on a bank statement in the stored format (``bank_processor.build_data``).

    ``unread_lines``: per page, lines inside the transaction list that hold amounts but were
    not understood as a row, a balance line or a total (text reading only).
    """
    rows: list[Mapping[str, Any]] = list(data.get("transactions") or [])
    info: Mapping[str, Any] = data.get("bank") or {}
    problems: list[Problem] = []
    if not rows:
        problems.append(Problem("no_rows", "No transaction rows were found."))

    undated = [row for row in rows if not _date(row.get("date"))]
    if undated:
        problems.append(
            Problem(
                "rows_without_date", f"{len(undated)} rows have no readable date.", _pages(undated)
            )
        )
    no_amount = [row for row in rows if _signed(row) is None]
    if no_amount:
        problems.append(
            Problem(
                "rows_without_amount",
                f"{len(no_amount)} rows have no readable amount.",
                _pages(no_amount),
            )
        )
    unread = {page: count for page, count in (unread_lines or {}).items() if count}
    if unread:
        problems.append(
            Problem(
                "lines_not_understood",
                f"{sum(unread.values())} lines with amounts were not understood.",
                tuple(sorted(unread)),
            )
        )

    opening, closing = _money(data.get("opening_balance")), _money(data.get("closing_balance"))
    if opening is None or closing is None:
        problems.append(Problem("balance_missing", "Opening or closing balance was not found."))
    elif rows and not no_amount:
        moves = sum((_signed(row) or ZERO for row in rows), ZERO)
        if opening + moves != closing:
            problems.append(
                Problem(
                    "closing_mismatch",
                    "Opening balance with the rows does not give the closing balance.",
                    _pages(rows),
                )
            )

    unbalanced = [row for row in rows if row.get("unbalanced")]
    if unbalanced:
        problems.append(
            Problem(
                "rows_do_not_add_up",
                f"{len(unbalanced)} rows sit between printed balances they do not explain.",
                _pages(unbalanced),
            )
        )
    duplicates = _duplicates(rows)
    if duplicates:
        problems.append(
            Problem(
                "duplicate_rows",
                f"{len(duplicates)} rows repeat the row before them.",
                _pages(duplicates),
            )
        )
    unsure = [row for row in rows if row.get("direction_unsure")]
    if unsure:
        problems.append(
            Problem(
                "direction_ambiguous",
                f"{len(unsure)} rows could be a withdrawal or a deposit; the balances allow both.",
                _pages(unsure),
                ambiguous=True,
            )
        )

    facts = {
        "rows": len(rows),
        "pages_with_rows": list(_pages(rows)),
        "stretches": info.get("stretches", 0),
        "stretches_balanced": info.get("stretches_balanced", 0),
    }
    return QualityReport(_status(problems, len(rows)), tuple(problems), facts)


def _duplicates(rows: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    """A row identical to the one before it, printed balance included. Two equal payments on
    one day are normal; with the same printed balance after both, one is a copy."""
    keys = ("date", "description", "debit", "credit", "balance")
    return [
        row
        for before, row in pairwise(rows)
        if row.get("balance") is not None and all(row.get(k) == before.get(k) for k in keys)
    ]


def assess_card(data: Mapping[str, Any], printed_rows: int | None) -> QualityReport:
    """Checks on a credit card statement in the stored per-page format.

    The full checks (purchases and payments totals, totals per card) run on the review page
    (``services.card_statement``); these are the ones that decide whether to ask the model.
    """
    rows: list[Mapping[str, Any]] = list(data.get("transactions") or [])
    problems: list[Problem] = []
    if not rows:
        problems.append(Problem("no_rows", "No transaction rows were found."))
    if printed_rows is not None and printed_rows != len(rows):
        problems.append(
            Problem(
                "row_count_mismatch",
                f"The text shows {printed_rows} transaction lines; {len(rows)} were read.",
            )
        )
    missed = [row for row in data.get("missed_lines") or [] if isinstance(row, Mapping)]
    if missed:
        problems.append(
            Problem("lines_not_read", f"{len(missed)} printed rows were not read.", _pages(missed))
        )
    if data.get("opening_balance") is None or data.get("closing_balance") is None:
        problems.append(Problem("balance_missing", "Previous or new balance was not found."))
    facts = {"rows": len(rows), "printed_rows": printed_rows}
    return QualityReport(_status(problems, len(rows)), tuple(problems), facts)


# --------------------------------------------------------------- model calls


@dataclass
class ModelCall:
    purpose: str  # "page", "summary", "missed_rows", "fallback_page"
    page: int
    duration_ms: int
    model: str
    prompt_tokens: int | None = None
    output_tokens: int | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "purpose": self.purpose,
            "page": self.page,
            "duration_ms": self.duration_ms,
            "model": self.model,
            "prompt_tokens": self.prompt_tokens,
            "output_tokens": self.output_tokens,
        }


@dataclass
class ExtractionRecord:
    """Stored with the result (``structured_data["extraction"]``): how it was read, how good
    the reading is, and why and where the model helped. No statement content in here
    except page numbers and problem codes."""

    primary: str  # "pdf_text", "pdf_positions", "model_pages", "vision"
    calls: list[ModelCall] = field(default_factory=list)
    fallback_reasons: list[str] = field(default_factory=list)
    fallback_pages: list[int] = field(default_factory=list)
    fallback_outcome: str = ""  # "used", "kept_text", "failed", or "" when not asked
    fallback_error: str = ""
    primary_quality: QualityReport | None = None
    quality: QualityReport | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "primary": self.primary,
            "quality": self.quality.as_dict() if self.quality else None,
            "primary_quality": self.primary_quality.as_dict() if self.primary_quality else None,
            "fallback": {
                "used": bool(self.fallback_outcome),
                "reasons": self.fallback_reasons,
                "pages": self.fallback_pages,
                "outcome": self.fallback_outcome,
                "error": self.fallback_error,
            },
            "model_calls": [call.as_dict() for call in self.calls],
            "model_duration_ms": sum(call.duration_ms for call in self.calls),
        }
