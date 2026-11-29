"""Extraction of a bank account statement.

PDFs whose rows can be read from the text are read by code alone. Scans and other layouts
go to the model one page at a time; it only copies what is printed. Either way, withdrawals
and deposits are decided from the printed balances (``extraction.bank_processor``).
"""

from __future__ import annotations

import logging
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from pydantic import ValidationError

from document_intake.conf import intake_settings
from document_intake.exceptions import MalformedModelOutput
from document_intake.extraction import bank_processor as bank
from document_intake.extraction import prompts, schemas
from document_intake.extraction import statement_processor as card
from document_intake.providers.base import ExtractionProvider, ModelRequest

if TYPE_CHECKING:
    from .extraction import PreparedInput

logger = logging.getLogger(__name__)
ZERO = Decimal("0.00")

ATTEMPTS = 2  # the first call plus one retry
TEXT_MODEL_NAME = "pdf-text"


def _ask(
    provider: ExtractionProvider, request: ModelRequest, page: int
) -> tuple[bank.BankPage, str]:
    for attempt in range(ATTEMPTS):
        response = provider.complete_json(request)
        try:
            return bank.BankPage.model_validate(response.data), response.model_name
        except ValidationError as exc:
            # Only counts go to the log: the error text would contain document content.
            logger.warning(
                "bank page did not validate",
                extra={"page": page, "attempt": attempt + 1, "errors": exc.error_count()},
            )
    raise MalformedModelOutput(f"Page {page}: the model output does not match the schema.")


def extract_bank_statement(
    provider: ExtractionProvider, prepared: PreparedInput
) -> tuple[dict[str, Any], str] | None:
    """(statement data, model name), or None to use the older single request."""
    pages = card.split_pages(prepared.checking_text)
    if not prepared.vision and intake_settings.BANK_ROWS_FROM_TEXT:
        statement = bank.rows_from_text(pages)
        if statement is not None:
            found = _from_text(provider, prepared, pages, statement)
            if _misses(found[0]) == 0 or not intake_settings.BANK_MODEL_BY_PAGE:
                return found
            # A layout code reads only in part: let the model copy the pages too, and keep
            # whichever reading the printed balances explain better.
            logger.info("bank text rows do not add up; asking the model")
            other = _by_page(provider, prepared, pages)
            return other if _misses(other[0]) < _misses(found[0]) else found
    if not intake_settings.BANK_MODEL_BY_PAGE:
        return None
    return _by_page(provider, prepared, pages)


def _misses(data: dict[str, Any]) -> int:
    """How badly a reading fits its own balances: stretches that do not add up, plus one
    when opening + deposits - withdrawals is not the closing balance (or either is missing)."""
    info = data["bank"]
    misses = int(info["stretches_unbalanced"])
    opening, closing = bank.amount(data["opening_balance"]), bank.amount(data["closing_balance"])
    if opening is None or closing is None:
        return misses + 1
    moves = sum(
        (bank.amount(t["credit"]) or ZERO) - (bank.amount(t["debit"]) or ZERO)
        for t in data["transactions"]
    )
    return misses + (opening + moves != closing)


def _system() -> str:
    return prompts.bank_system_prompt(str(intake_settings.DEFAULT_CURRENCY))


def _general(summary: dict[str, Any], text: str) -> None:
    """Institution and currency, when not printed next to a label."""
    if not summary.get("institution"):
        summary["institution"] = bank.institution_in(text)
    if not summary.get("currency"):
        summary["currency"] = bank.currency_in(text, str(intake_settings.DEFAULT_CURRENCY))


def _from_text(
    provider: ExtractionProvider,
    prepared: PreparedInput,
    pages: list[str],
    statement: bank.ReadStatement,
) -> tuple[dict[str, Any], str]:
    summary = bank.read_summary(pages, bank.text_lines_of_rows(pages))
    for key, value in statement.summary.items():
        summary.setdefault(key, value)
    _general(summary, prepared.text)
    model = TEXT_MODEL_NAME
    opening, closing = bank.choose_balances(statement, summary)
    _, end = bank.period_dates(summary)
    if (opening is None or closing is None or end is None) and intake_settings.BANK_MODEL_BY_PAGE:
        # Asked once, for what the text does not label; the text's own values still win.
        request = ModelRequest(
            _system(),
            prompts.text_user_prompt(prompts.bank_page_prompt(1, len(pages)), pages[0]),
            schemas.BANK_PAGE_SCHEMA,
        )
        answer, model = _ask(provider, request, 1)
        for key, value in bank.model_summary([(1, answer)]).items():
            if not summary.get(key):
                summary[key] = value
    data = bank.build_data(statement, summary, in_text=None, from_text=True)
    logger.info("bank statement read from text", extra={"rows": len(statement.rows)})
    return data, model


def _by_page(
    provider: ExtractionProvider, prepared: PreparedInput, pages: list[str]
) -> tuple[dict[str, Any], str]:
    system = _system()
    requests: list[tuple[int, ModelRequest]] = []
    if prepared.vision:
        count = len(prepared.images)
        ocr_pages = pages if len(pages) == count else None
        for number, image in enumerate(prepared.images, 1):
            if (
                ocr_pages is not None
                and number > 1
                and not any(c.isdigit() for c in ocr_pages[number - 1])
            ):
                continue  # OCR found no number at all on this page
            user = prompts.image_user_prompt(prompts.bank_page_prompt(number, count), 1)
            requests.append(
                (
                    number,
                    ModelRequest(
                        system, user, schemas.BANK_PAGE_SCHEMA, images=(image,), vision=True
                    ),
                )
            )
    else:
        for number, page in enumerate(pages, 1):
            if not card.needs_model(page, number):
                continue
            user = prompts.text_user_prompt(prompts.bank_page_prompt(number, len(pages)), page)
            requests.append((number, ModelRequest(system, user, schemas.BANK_PAGE_SCHEMA)))

    answers: list[tuple[int, bank.BankPage]] = []
    model = ""
    for number, request in requests:
        answer, model = _ask(provider, request, number)
        answers.append((number, answer))
    statement = bank.rows_from_pages(answers)
    summary = bank.model_summary(answers)
    _general(summary, prepared.checking_text)
    in_text = bank.text_amounts(prepared.checking_text)
    data = bank.build_data(statement, summary, in_text=in_text, from_text=False)
    return data, model
