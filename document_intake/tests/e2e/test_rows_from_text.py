"""Rows read straight from the PDF text: the model is not asked for transactions at all."""

import copy

import pytest
from django.urls import reverse

from document_intake.models import DocType
from document_intake.services.extraction import run_extraction
from document_intake.tests.card_fixtures import (
    AMEX_TEXT,
    BMO_TEXT,
    CIBC_TEXT,
    SCOTIA_TEXT,
    TD_TEXT,
    PageProvider,
    make_pdf,
    page,
    row,
)
from document_intake.tests.factories import DocumentFactory

pytestmark = pytest.mark.django_db
ALL_OK = {"closing_ok": True, "debits_ok": True, "credits_ok": True, "rows_ok": True}


class NoModel(PageProvider):
    """Fails the test if the model is asked to read pages."""

    def __init__(self, summary=None):
        super().__init__({}, summary=summary)

    def complete_json(self, request):
        assert "Read only the statement's account summary" in request.user, "model was asked"
        return super().complete_json(request)


def statement(user, text, provider=None):
    doc = DocumentFactory(
        uploaded_by=user, content=make_pdf(text), doc_type=DocType.CREDIT_CARD_STATEMENT
    )
    provider = provider or NoModel()
    run_extraction(doc.id, provider)
    doc.refresh_from_db()
    return doc, provider


def api(client, doc):
    return client.get(reverse("document_intake_api:document-result", args=[doc.id])).json()


@pytest.mark.parametrize(
    ("text", "debits", "credits", "closing", "cards"),
    [
        (BMO_TEXT, "6988.41", "7296.26", "6988.41", {"6915", "3664", "5124"}),
        (TD_TEXT, "21489.43", "22502.90", "19717.42", {""}),
        (CIBC_TEXT, "50.00", "105.00", "145.00", {"7104"}),
        (SCOTIA_TEXT, "45.00", "100.00", "145.00", {"4016"}),
        (AMEX_TEXT, "102.00", "255.00", "147.00", {"2009"}),
    ],
    ids=["bmo", "td", "cibc", "scotia", "amex"],
)
def test_statement_read_without_the_model(
    auth_client, user, text, debits, credits, closing, cards
) -> None:
    doc, provider = statement(user, text)
    data = api(auth_client, doc)
    assert provider.asked == []
    assert data["status"] == "ok", data["warnings"]
    assert {k: data["checks"][k] for k in ALL_OK} == ALL_OK
    assert data["totals"]["total_debits"] == debits
    assert data["totals"]["total_credits"] == credits
    assert data["balance"]["calculated_closing"] == closing
    assert {r["card_last4"] for r in data["debits"] + data["credits"]} == cards
    assert all(r["date"] for r in data["debits"] + data["credits"])
    assert any("read straight from the PDF text" in n for n in data["notes"])
    assert doc.latest_result().model_name == "pdf-text"


def test_amex_rewards_page_is_not_read_twice(auth_client, user) -> None:
    """Seen on Amex: the rewards page repeats every purchase; they came back twice."""
    doc, _ = statement(user, AMEX_TEXT)
    data = api(auth_client, doc)
    assert len(data["debits"]) == 3  # 60.00, 40.00 and the interest
    assert [r["amount"] for r in data["credits"]] == ["50.00", "200.00", "5.00"]
    detail = next(c for c in data["check_details"] if c["code"] == "credits_ok")
    assert (
        "Payments 200.00 + Other credits 50.00 + Other charges 5.00 = 255.00" in (detail["message"])
    )
    fields = {f["key"]: f["value"] for f in data["header_fields"]}
    assert fields["statement_period_end"] == "2025-12-09"
    first = data["credits"][0]
    assert first["transaction_number"] == "S0002532610091504770193"


def test_bmo_trans_id_and_tax_from_the_text(auth_client, user) -> None:
    doc, _ = statement(user, BMO_TEXT)
    first = next(r for r in api(auth_client, doc)["debits"] if r["amount"] == "14.98")
    assert (first["transaction_number"], first["pre_tax"], first["tax"]) == (
        "626300001",
        "13.26",
        "1.72",
    )


def test_summary_the_text_does_not_label_is_asked_once(auth_client, user) -> None:
    text = [
        [x for x in lines if not x.startswith(("Previous Balance", "Equals"))]
        for lines in AMEX_TEXT
    ]
    answer = page([], previous_balance="$300.00", new_balance="$147.00")
    doc, provider = statement(user, text, NoModel(summary=answer))
    assert provider.asked == [0]  # the summary only
    data = api(auth_client, doc)
    assert data["checks"]["closing_ok"] is True


def test_unknown_row_layout_goes_to_the_model(auth_client, user) -> None:
    text = [
        ["Previous Balance $10.00", "New Balance $15.00", "Purchase at SHOP on 2026-01-05 5.00"]
    ]
    pages = {1: page([row("2026-01-05", None, "SHOP", "5.00")], statement_date="2026-01-10")}
    doc, provider = statement(user, text, PageProvider(copy.deepcopy(pages)))
    assert provider.asked == [1]
    assert api(auth_client, doc)["balance"]["calculated_closing"] == "15.00"


def test_how_it_was_read_is_recorded(user) -> None:
    doc, _ = statement(user, BMO_TEXT)
    record = doc.latest_result().structured_data["extraction"]
    assert record["primary"] == "pdf_text"
    assert record["quality"]["status"] == "extraction_success"
    assert record["model_calls"] == []
    assert record["fallback"]["used"] is False


def test_model_calls_are_recorded_with_their_reason(user) -> None:
    text = [
        ["Previous Balance $10.00", "New Balance $15.00", "Purchase at SHOP on 2026-01-05 5.00"]
    ]
    pages = {1: page([row("2026-01-05", None, "SHOP", "5.00")], statement_date="2026-01-10")}
    doc, _ = statement(user, text, PageProvider(copy.deepcopy(pages)))
    record = doc.latest_result().structured_data["extraction"]
    assert record["primary"] == "model_pages"
    assert record["fallback"]["reasons"] == ["row_layout_not_recognised"]
    assert [(c["purpose"], c["page"]) for c in record["model_calls"]] == [("page", 1)]


def test_summary_call_is_recorded_as_summary(user) -> None:
    text = [
        [x for x in lines if not x.startswith(("Previous Balance", "Equals"))]
        for lines in AMEX_TEXT
    ]
    answer = page([], previous_balance="$300.00", new_balance="$147.00")
    doc, _ = statement(user, text, NoModel(summary=answer))
    record = doc.latest_result().structured_data["extraction"]
    assert record["primary"] == "pdf_text"
    assert [c["purpose"] for c in record["model_calls"]] == ["summary"]
