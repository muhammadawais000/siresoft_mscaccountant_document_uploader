"""Bank statements: the model (Qwen) helps only where the PDF text reading fails a check,
only for those pages, and its reading is kept only when the same checks find it better.
Names are invented."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

import pytest

from document_intake.exceptions import ProviderUnavailable
from document_intake.extraction import quality
from document_intake.models import DocumentStatus
from document_intake.providers.base import ModelRequest, ModelResponse
from document_intake.services.model_calls import RecordingProvider
from document_intake.tests.card_fixtures import make_pdf
from document_intake.tests.e2e.test_bank_statement import (
    OVERDRAFT_TEXT,
    BankPages,
    lines,
    row,
    run,
    summary,
)

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _page_by_page(settings) -> None:
    settings.DOCUMENT_INTAKE = {
        **settings.DOCUMENT_INTAKE,
        "BANK_ROWS_FROM_TEXT": True,
        "BANK_MODEL_BY_PAGE": True,
        "OCR_ENABLED": False,
    }


PAGE_1 = [
    "Northern Trust Bank Business Banking statement",
    "For the period ending January 31, 2026",
    "Date Description Amounts debited Amounts credited Balance($)",
    "Dec31 Opening balance 1,000.00",
    "Jan03 Deposit 200.00 1,200.00",
    "Jan04 Cheque,NO.12 50.00 1,150.00",
    "Page 1 of 2",
]
# Page 2: the wire's amount is printed where code does not look for it.
PAGE_2 = [
    "Date Description Amounts debited Amounts credited Balance($)",
    "Jan10 Wire received - 1,650.00",
    "500.00 (see note)",
    "Jan12 Service fee 25.00 1,625.00",
    "Closing balance 1,625.00",
    "Page 2 of 2",
]
MODEL_PAGE_2 = {
    "summary": summary(),
    "transactions": [
        row("Jan10", "Wire received", deposit="500.00", balance="1,650.00"),
        row("Jan12", "Service fee", withdrawal="25.00", balance="1,625.00"),
        row(None, "Closing balance", balance="1,625.00"),
    ],
}
EXPECTED = [
    ("Deposit", None, Decimal("200.00")),
    ("Cheque,NO.12", Decimal("50.00"), None),
    ("Wire received", None, Decimal("500.00")),
    ("Service fee", Decimal("25.00"), None),
]


def issue_codes(result) -> set[str]:
    return {issue.rule_code for issue in result.issues.all()}


def test_simple_statement_makes_no_model_call(user) -> None:
    provider = BankPages()
    result = run(user, make_pdf(OVERDRAFT_TEXT), provider)
    record = result.structured_data["extraction"]
    assert provider.asked == []
    assert record["primary"] == "pdf_text"
    assert record["quality"]["status"] == "extraction_success"
    assert record["fallback"] == {
        "used": False,
        "reasons": [],
        "pages": [],
        "outcome": "",
        "error": "",
    }
    assert record["model_calls"] == []
    assert "readings" not in result.structured_data


def test_only_the_problem_page_goes_to_the_model(user) -> None:
    provider = BankPages({2: MODEL_PAGE_2})
    result = run(user, make_pdf([PAGE_1, PAGE_2]), provider)

    assert provider.asked == [2]
    assert lines(result) == EXPECTED
    data = result.structured_data
    record = data["extraction"]
    assert record["fallback"]["outcome"] == "used"
    assert record["fallback"]["pages"] == [2]
    assert "lines_not_understood" in record["fallback"]["reasons"]
    assert record["primary_quality"]["status"] == "extraction_partial"
    assert record["quality"]["status"] == "extraction_success"
    assert [(c["purpose"], c["page"]) for c in record["model_calls"]] == [("fallback_page", 2)]
    # Both readings are kept, and what differs between them.
    assert set(data["readings"]) == {"pdf_text", "model_pages"}
    assert data["differences"] == [
        {
            "page": 2,
            "rows_text": 1,
            "rows_model": 2,
            "only_in_text": [],
            "only_in_model": ["500.00"],
        }
    ]
    assert "extraction_fallback" in issue_codes(result)
    assert not {"balance_mismatch", "running_balance_mismatch"} & issue_codes(result)


class Failing(BankPages):
    def __init__(self, error: Exception) -> None:
        super().__init__()
        self.error = error

    def complete_json(self, request: ModelRequest) -> ModelResponse:
        self.asked.append(0)
        raise self.error


def test_model_unavailable_keeps_the_text_reading(user) -> None:
    provider = Failing(ProviderUnavailable("Ollama timed out."))
    result = run(user, make_pdf([PAGE_1, PAGE_2]), provider)

    assert provider.asked == [0]  # one attempt, then the text reading stands
    result.document.refresh_from_db()
    assert result.document.status == DocumentStatus.NEEDS_REVIEW
    record = result.structured_data["extraction"]
    assert record["fallback"]["outcome"] == "failed"
    assert record["fallback"]["error"] == "ProviderUnavailable"
    assert "extraction_fallback_failed" in issue_codes(result)
    assert len(lines(result)) == 3  # what the text gave; the problems are reported


class BadJson(BankPages):
    def complete_json(self, request: ModelRequest) -> ModelResponse:
        self.asked.append(0)
        return ModelResponse({"summary": {}, "transactions": "not a list"}, "fake-text", 1)


def test_invalid_model_output_keeps_the_text_reading(user) -> None:
    provider = BadJson()
    result = run(user, make_pdf([PAGE_1, PAGE_2]), provider)
    assert provider.asked == [0, 0]  # the request and one retry
    record = result.structured_data["extraction"]
    assert (record["fallback"]["outcome"], record["fallback"]["error"]) == (
        "failed",
        "MalformedModelOutput",
    )


def test_a_worse_model_reading_is_not_used(user) -> None:
    worse = {"summary": summary(), "transactions": []}
    provider = BankPages({2: worse})
    result = run(user, make_pdf([PAGE_1, PAGE_2]), provider)
    record = result.structured_data["extraction"]
    assert record["fallback"]["outcome"] == "kept_text"
    assert len(lines(result)) == 3
    assert result.model_name == "pdf-text"
    assert set(result.structured_data["readings"]) == {"pdf_text", "model_pages"}


# --------------------------------------------------------------------- quality units


def bank_data(rows: list[dict[str, Any]], opening="100.00", closing="90.00") -> dict[str, Any]:
    return {"opening_balance": opening, "closing_balance": closing, "transactions": rows}


def tx(debit=None, credit=None, balance=None, page=1, **extra) -> dict[str, Any]:
    return {
        "date": "2026-01-05",
        "description": "Fee",
        "debit": debit,
        "credit": credit,
        "balance": balance,
        "page": page,
        **extra,
    }


def test_quality_success() -> None:
    report = quality.assess_bank(bank_data([tx(debit="10.00", balance="90.00")]))
    assert report.status == quality.Quality.SUCCESS
    assert report.reliable


def test_quality_failed_without_rows() -> None:
    assert quality.assess_bank(bank_data([])).status == quality.Quality.FAILED


def test_quality_ambiguous_direction() -> None:
    rows = [tx(debit="10.00", balance="90.00", direction_unsure=True)]
    report = quality.assess_bank(bank_data(rows))
    assert report.status == quality.Quality.AMBIGUOUS
    assert [p.code for p in report.problems] == ["direction_ambiguous"]


def test_quality_partial_problems_point_at_pages() -> None:
    rows = [
        tx(debit="10.00", balance="90.00", page=1),
        tx(debit="10.00", balance="90.00", page=2, unbalanced=True),
    ]
    report = quality.assess_bank(bank_data(rows), {3: 2})
    assert report.status == quality.Quality.PARTIAL
    codes = {p.code: p.pages for p in report.problems}
    assert codes["duplicate_rows"] == (2,)
    assert codes["rows_do_not_add_up"] == (2,)
    assert codes["lines_not_understood"] == (3,)
    assert codes["closing_mismatch"] == (1, 2)


def test_recording_provider_keeps_tokens_and_purpose() -> None:
    class Tokens(BankPages):
        def complete_json(self, request: ModelRequest) -> ModelResponse:
            return ModelResponse({}, "qwen", 7, prompt_tokens=120, output_tokens=30)

    record = quality.ExtractionRecord(primary="pdf_text")
    provider = RecordingProvider(Tokens(), record)
    with provider.purpose("fallback_page"):
        provider.complete_json(ModelRequest("s", "task\n\nThis is page 3 of 4.", {}))
    assert record.as_dict()["model_calls"] == [
        {
            "purpose": "fallback_page",
            "page": 3,
            "duration_ms": 7,
            "model": "qwen",
            "prompt_tokens": 120,
            "output_tokens": 30,
        }
    ]
    assert provider.name == "fake"
