"""Card statements end to end: PDF -> per-page answers -> report, API, page and edits."""

import copy
import re
from decimal import Decimal

import pytest
from django.test import Client
from django.urls import reverse

from document_intake.exceptions import MalformedModelOutput
from document_intake.extraction import statement_processor as sp
from document_intake.models import DocType, DocumentStatus
from document_intake.services import lifecycle
from document_intake.services.extraction import run_extraction
from document_intake.tests.card_fixtures import (
    BMO_PAGES,
    BMO_TEXT,
    CIBC_PAGES,
    CIBC_TEXT,
    SCOTIA_PAGES,
    SCOTIA_TEXT,
    TD_PAGES,
    TD_TEXT,
    PageProvider,
    make_pdf,
    page,
)
from document_intake.tests.conftest import make_image
from document_intake.tests.factories import DocumentFactory

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def model_reads_the_rows(settings):
    """These tests cover the model's road (scans, unknown layouts) and the model mistakes it
    must survive. Rows read straight from the PDF text are tested in test_rows_from_text."""
    settings.DOCUMENT_INTAKE = {**settings.DOCUMENT_INTAKE, "CARD_ROWS_FROM_TEXT": False}


HTMX = {"HTTP_HX_REQUEST": "true"}
TEXT = {"bmo": BMO_TEXT, "td": TD_TEXT, "cibc": CIBC_TEXT, "scotia": SCOTIA_TEXT}
PAGES = {"bmo": BMO_PAGES, "td": TD_PAGES, "cibc": CIBC_PAGES, "scotia": SCOTIA_PAGES}


def extract(user, name, change=None, missed=None, text=None, summary=None):
    pages = copy.deepcopy(PAGES[name])
    if change:
        change(pages)
    doc = DocumentFactory(
        uploaded_by=user,
        content=make_pdf(text or TEXT[name]),
        doc_type=DocType.CREDIT_CARD_STATEMENT,
    )
    provider = PageProvider(pages, missed, summary)
    run_extraction(doc.id, provider)
    doc.refresh_from_db()
    return doc, provider


def api(client, doc):
    return client.get(reverse("document_intake_api:document-result", args=[doc.id])).json()


@pytest.fixture
def staff_client(staff_user):
    client = Client()
    client.force_login(staff_user)
    return client


def test_bmo_response(auth_client, user) -> None:
    doc, provider = extract(user, "bmo")
    assert provider.asked == [1, 2]  # legal pages and the totals-only page are not sent
    assert "inside the section of card 3664" in provider.requests[1].user
    data = api(auth_client, doc)
    assert data["status"] == "ok", data["warnings"]
    assert data["checks"] == {
        "closing_ok": True,
        "debits_ok": True,
        "credits_ok": True,
        "rows_ok": True,
        "section_ok": True,
    }
    assert data["balance"] == {
        "previous": "7296.26",
        "total_credits": "7296.26",
        "total_debits": "6988.41",
        "calculated_closing": "6988.41",
        "printed_closing": "6988.41",
    }
    assert [(r["card_last4"], r["amount"]) for r in data["credits"]] == [
        ("6915", "613.03"),
        ("6915", "6683.23"),
    ]
    first = data["debits"][0]
    assert (first["transaction_number"], first["pre_tax"], first["tax"], first["amount"]) == (
        "626300001",
        "13.26",
        "1.72",
        "14.98",
    )
    assert first["page"] == 1
    assert "6915" not in {r["card_last4"] for r in data["debits"]}


def test_old_response_keys_keep_their_meaning(auth_client, user) -> None:
    doc, _ = extract(user, "bmo")
    data = api(auth_client, doc)
    assert {"header_fields", "lines", "issues", "version"} <= data.keys()
    purchase = next(x for x in data["lines"] if x["debit"] == "14.98")
    assert purchase["amount"] == "-14.98"
    assert purchase["credit"] is None


def test_td_response(auth_client, user) -> None:
    doc, provider = extract(user, "td")
    assert provider.asked == [1, 3]
    data = api(auth_client, doc)
    assert data["status"] == "ok", data["warnings"]
    assert data["checks"]["section_ok"] is None  # TD prints no totals per card
    assert data["balance"]["calculated_closing"] == "19717.42"
    assert (len(data["debits"]), len(data["credits"])) == (33, 7)
    names = {r["description"] for r in data["debits"] + data["credits"]}
    assert not any("BALANCE" in name for name in names)
    assert sum("not a transaction" in w for w in data["warnings"]) == 2
    codes = {i["rule_code"] for i in data["issues"]}
    assert "date_outside_period" not in codes  # Oct 5 purchases posted inside the period
    assert {i["severity"] for i in data["issues"]} == {"warning"}


def test_missing_row_is_found_and_blocks_approval(auth_client, user, staff_user) -> None:
    def drop_one(pages):
        pages[2]["transactions"].pop(4)

    # The second request gets nothing back either.
    doc, provider = extract(user, "bmo", drop_one, missed={2: page([])})
    assert provider.asked == [1, 2, -2]
    data = api(auth_client, doc)
    assert data["status"] == "needs_review"
    assert data["checks"]["rows_ok"] is False
    assert data["checks"]["closing_ok"] is False
    assert data["checks"]["section_ok"] is False
    assert any("26 rows extracted, 27 rows printed" in w for w in data["warnings"])
    with pytest.raises(lifecycle.ApprovalBlocked):
        lifecycle.approve(doc, staff_user)


def test_null_amount_is_flagged(auth_client, user) -> None:
    def blank(pages):
        pages[1]["transactions"][0].update(amount=None, amount_raw=None)

    doc, _ = extract(user, "bmo", blank)
    data = api(auth_client, doc)
    assert [r["card_last4"] for r in data["unclassified"]] == ["6915"]
    assert data["checks"]["rows_ok"] is False
    assert data["balance"]["calculated_closing"] is None


def test_bad_page_is_retried_once(user) -> None:
    class FlakyProvider(PageProvider):
        def complete_json(self, request):
            response = super().complete_json(request)
            if len(self.asked) == 1:
                response.data["rows_returned"] = "many"
                return response
            return type(response)(copy.deepcopy(BMO_PAGES[self.asked[-1]]), "fake-text", 1)

    doc = DocumentFactory(
        uploaded_by=user, content=make_pdf(BMO_TEXT), doc_type=DocType.CREDIT_CARD_STATEMENT
    )
    provider = FlakyProvider(copy.deepcopy(BMO_PAGES))
    assert run_extraction(doc.id, provider) is not None
    assert provider.asked == [1, 1, 2]


def test_page_that_stays_bad_fails_loudly(user) -> None:
    pages = copy.deepcopy(BMO_PAGES)
    pages[2]["rows_returned"] = "many"
    doc = DocumentFactory(
        uploaded_by=user, content=make_pdf(BMO_TEXT), doc_type=DocType.CREDIT_CARD_STATEMENT
    )
    with pytest.raises(MalformedModelOutput):
        run_extraction(doc.id, PageProvider(pages))


def test_scan_cannot_count_rows(auth_client, user) -> None:
    doc = DocumentFactory(
        uploaded_by=user,
        content=make_image(),
        mime_type="image/png",
        original_filename="scan.png",
        doc_type=DocType.CREDIT_CARD_STATEMENT,
    )
    pages = {1: copy.deepcopy(BMO_PAGES[1])}
    run_extraction(doc.id, PageProvider(pages))
    data = api(auth_client, doc)
    assert data["checks"]["rows_ok"] is None
    assert data["status"] == "needs_review"


def test_review_page_tables_and_checks(staff_client, user) -> None:
    doc, _ = extract(user, "bmo")
    html = staff_client.get(
        reverse("document_intake:document-review", kwargs={"pk": doc.pk})
    ).content.decode()
    for text in ("Debits (purchases)", "Credits (payments and cashback)", "6,988.41", "803.98"):
        assert text in html
    assert ">Tax<" in html
    assert 'id="card-banner"' not in html
    assert html.count("checks__item--ok") == 5


def test_review_page_hides_tax_and_shows_banner(staff_client, user) -> None:
    def drop_one(pages):
        pages[3]["transactions"].pop(0)

    doc, _ = extract(user, "td", drop_one, missed={3: page([])})
    html = staff_client.get(
        reverse("document_intake:document-review", kwargs={"pk": doc.pk})
    ).content.decode()
    assert ">Tax<" not in html
    assert 'id="card-banner"' in html
    assert "checks__item--bad" in html


def test_edit_recalculates_and_minus_moves_the_row(staff_client, auth_client, user) -> None:
    doc, _ = extract(user, "bmo")
    line = doc.latest_result().lines.get(debit=Decimal("14.98"))
    target = reverse("document_intake:edit-line", kwargs={"pk": doc.pk, "line_id": line.pk})

    html = staff_client.post(target, {"charge": "-14.98"}, **HTMX).content.decode()
    assert 'id="card-banner"' in html
    line.refresh_from_db()
    assert (line.debit, line.credit) == (None, Decimal("14.98"))
    assert api(auth_client, doc)["checks"]["closing_ok"] is False

    html = staff_client.post(target, {"payment": "-14.98"}, **HTMX).content.decode()
    assert 'id="card-banner"' not in html
    line.refresh_from_db()
    assert (line.debit, line.credit) == (Decimal("14.98"), None)
    assert api(auth_client, doc)["status"] == "ok"


def test_added_row_waits_for_an_amount(staff_client, user) -> None:
    doc, _ = extract(user, "bmo")
    html = staff_client.post(
        reverse("document_intake:add-line", kwargs={"pk": doc.pk}), **HTMX
    ).content.decode()
    assert "Rows without an amount" in html
    assert "Cannot calculate" in html


def test_older_card_results_keep_the_old_table(staff_client, user) -> None:
    doc, _ = extract(user, "bmo")
    result = doc.latest_result()
    result.structured_data = {"transactions": []}
    result.save(update_fields=["structured_data"])
    html = staff_client.get(
        reverse("document_intake:document-review", kwargs={"pk": doc.pk})
    ).content.decode()
    assert "Totals check" in html
    assert "Debits (purchases)" not in html


def test_status_stays_needs_review_until_a_person_approves(user) -> None:
    doc, _ = extract(user, "bmo")
    assert doc.status == DocumentStatus.NEEDS_REVIEW


def _flip(item):
    raw = item["amount_raw"]
    item["amount_raw"] = raw.replace("-", "") if "-" in raw else f"-{raw.replace(' ', '')}"
    item["amount"] = item["amount_raw"].replace("$", "").replace(",", "").replace(" ", "")


@pytest.mark.parametrize(("name", "debits", "credits"), [("bmo", 25, 2), ("td", 33, 7)])
def test_sign_comes_from_the_pdf_even_if_the_model_gets_it_wrong(
    auth_client, user, name, debits, credits
) -> None:
    def flip_all(pages):
        for answer in pages.values():
            for item in answer["transactions"]:
                _flip(item)

    doc, _ = extract(user, name, flip_all)
    data = api(auth_client, doc)
    assert (len(data["debits"]), len(data["credits"])) == (debits, credits)
    assert data["status"] == "ok", data["warnings"]
    assert not any("sign" in w for w in data["warnings"])
    assert any("sign printed in the PDF was used" in n for n in data["notes"])


def test_last_row_under_a_new_card_is_asked_for_again(auth_client, user) -> None:
    """Seen with qwen2.5:7b: page 2 ended at card 3664's totals and left out card 5124's row."""
    touchbistro = copy.deepcopy(BMO_PAGES[2]["transactions"][-1])

    def drop_last(pages):
        pages[2]["transactions"].pop()

    doc, provider = extract(user, "bmo", drop_last, missed={2: page([touchbistro])})
    assert provider.asked == [1, 2, -2]
    missed_request = provider.requests[-1].user
    assert "12/28 12/29 SHOP 25 TORONTO ON" in missed_request
    assert "SHOP 24" not in missed_request
    data = api(auth_client, doc)
    assert data["status"] == "ok", data["warnings"]
    assert data["checks"]["section_ok"] is True
    assert data["debits"][-1]["card_last4"] == "5124"
    assert [x["line_no"] for x in data["lines"]] == list(range(1, 28))


def test_balances_come_from_the_pdf_text(auth_client, user) -> None:
    """Seen with qwen2.5:7b: New Account Balance read as 7,942.00. The PDF label wins."""

    def misread(pages):
        pages[1]["summary"]["new_balance"] = "$ 7,942.00"
        pages[1]["summary"]["previous_balance"] = None

    doc, _ = extract(user, "bmo", misread)
    data = api(auth_client, doc)
    assert data["status"] == "ok", data["warnings"]
    assert data["balance"]["previous"] == "7296.26"
    assert data["balance"]["printed_closing"] == "6988.41"
    fields = {f["key"]: f["value"] for f in data["header_fields"]}
    assert fields["statement_date"] == "2026-01-03"
    assert fields["payment_due_date"] == "2026-01-24"
    # Not printed on BMO: the period ends on the statement date, the start is not guessed.
    assert fields["statement_period_end"] == "2026-01-03"
    assert fields["statement_period_start"] == ""


def test_td_dates_and_period_from_the_text(auth_client, user) -> None:
    doc, _ = extract(user, "td")
    fields = {f["key"]: f["value"] for f in api(auth_client, doc)["header_fields"]}
    assert fields["statement_date"] == "2025-11-05"
    assert fields["statement_period_start"] == "2025-10-07"
    assert fields["statement_period_end"] == "2025-11-05"


def test_amount_the_pdf_does_not_print_is_flagged(auth_client, user) -> None:
    """A layout whose summary labels are not recognised: the model's numbers are used,
    and one the PDF does not print is flagged."""
    side = re.compile(r" (?:PreviousBalance|CashAdvances) \$[\d,.]+$")
    labels = ("PREVIOUSSTATEMENTBALANCE", "Payments&", "Purchases&", "NEWBALANCE", "TOTALNEW")
    text = [
        [side.sub("", line) for line in lines if not line.startswith(labels)] for lines in TD_TEXT
    ]
    assert not sp.read_summary(["\n".join(lines) for lines in text]).keys() - {
        "statement_date",
        "period_start",
        "period_end",
    }

    def misread(pages):
        pages[1]["summary"]["fees"] = "$ 12.34"

    doc, _ = extract(user, "td", misread, text=text)
    data = api(auth_client, doc)
    assert data["status"] == "needs_review"
    assert any("12.34 is not printed anywhere in the PDF" in w for w in data["warnings"])
    assert "card_value_not_in_text" in {i["rule_code"] for i in data["issues"]}


def test_pre_tax_and_tax_come_from_the_pdf_line(auth_client, user) -> None:
    """Seen with qwen2.5:7b: page 2 rows came back without pre-tax and tax."""

    def drop_tax(pages):
        for item in pages[2]["transactions"]:
            item.update(pre_tax_amount=None, tax_amount=None)

    doc, _ = extract(user, "bmo", drop_tax)
    data = api(auth_client, doc)
    assert data["totals"]["total_pretax"] == "6184.43"
    assert data["totals"]["total_tax"] == "803.98"
    assert all(row["tax"] is not None for row in data["debits"])


def test_model_summary_in_the_wrong_box_is_not_used(auth_client, user) -> None:
    """Seen with qwen2.5:7b: BMO's TOTAL CREDITS came back as "payments and credits"
    (BMO prints no such label), and the check expected 7,909.29."""

    def wrong_box(pages):
        pages[1]["summary"]["payments_and_credits"] = "$ -7,296.26"

    doc, _ = extract(user, "bmo", wrong_box)
    data = api(auth_client, doc)
    assert data["checks"]["credits_ok"] is True, data["warnings"]
    assert data["status"] == "ok"
    detail = next(c for c in data["check_details"] if c["code"] == "credits_ok")
    assert "Payments 6,683.23 + Cash advance 613.03 = 7,296.26" in detail["message"]


def test_card_totals_the_pdf_does_not_print_are_not_taken_from_the_model(auth_client, user) -> None:
    """Seen with qwen2.5:7b on TD: section totals of 42,981.00 (rewards points), 2,000.00
    and 17,719.00, though TD prints no totals per card."""

    def invent(pages):
        pages[1]["section_totals"] = [
            {"card_last4": "8054", "total_credits": "$42,981.00", "total_debits": "$2,000.00"},
            {"card_last4": "8054", "total_credits": None, "total_debits": "$17,719.00"},
        ]

    doc, _ = extract(user, "td", invent)
    data = api(auth_client, doc)
    assert data["status"] == "ok", data["warnings"]
    assert data["checks"]["section_ok"] is None


def test_cibc_payment_printed_without_minus_is_a_credit(auth_client, user) -> None:
    """Seen on CIBC: "Your payments" lists PAYMENT THANK YOU 5,000.00 without a minus, and
    the model added an empty copy of it. Purchases came out 5,000 too high."""
    doc, _ = extract(user, "cibc")
    data = api(auth_client, doc)
    assert data["status"] == "ok", data["warnings"]
    assert [r["amount"] for r in data["credits"]] == ["100.00", "5.00"]
    assert [r["amount"] for r in data["debits"]] == ["30.00", "20.00"]
    assert data["unclassified"] == []
    assert data["balance"]["calculated_closing"] == "145.00"
    assert data["checks"] == {
        "closing_ok": True,
        "debits_ok": True,
        "credits_ok": True,
        "rows_ok": True,
        "section_ok": None,
    }
    assert any("payments heading; taken as credit" in note for note in data["notes"])
    assert not any("reads like a payment" in w for w in data["warnings"])


def test_scotia_layout(auth_client, user) -> None:
    """Seen on Scotia: no rows counted (a reference number comes first), "+ $60.51" not read,
    the interest-on-purchases line taken as the purchases total, balances with a minus."""
    doc, _ = extract(user, "scotia")
    data = api(auth_client, doc)
    assert data["status"] == "ok", data["warnings"]
    assert data["checks"] == {
        "closing_ok": True,
        "debits_ok": True,
        "credits_ok": True,
        "rows_ok": True,
        "section_ok": True,
    }
    assert data["balance"]["previous"] == "200.00"
    assert data["balance"]["printed_closing"] == "145.00"
    assert [r["amount"] for r in data["credits"]] == ["100.00"]
    assert data["totals"]["total_debits"] == "45.00"  # the interest row is a debit
    assert {r["card_last4"] for r in data["debits"] + data["credits"]} == {"4016"}
    detail = next(c for c in data["check_details"] if c["code"] == "debits_ok")
    assert "Purchases and other charges 40.00 + Interest 5.00 = 45.00" in detail["message"]


def _unlabelled_td():
    side = re.compile(r" (?:PreviousBalance|CashAdvances) \$[\d,.]+$")
    labels = ("PREVIOUSSTATEMENTBALANCE", "Payments&", "Purchases&", "NEWBALANCE", "TOTALNEW")
    return [
        [side.sub("", line) for line in lines if not line.startswith(labels)] for lines in TD_TEXT
    ]


def test_balances_without_their_minus_when_that_adds_up(auth_client, user) -> None:
    def minus(pages):
        pages[1]["summary"].update(previous_balance="-$20,730.89", new_balance="-$19,717.42")

    doc, provider = extract(user, "td", minus, text=_unlabelled_td())
    data = api(auth_client, doc)
    assert 0 not in provider.asked  # no second request needed
    assert data["checks"]["closing_ok"] is True
    assert data["balance"]["previous"] == "20730.89"
    assert any("read again and checked" in note for note in data["notes"])


def test_summary_is_asked_again_when_the_balances_do_not_add_up(auth_client, user) -> None:
    def misread(pages):
        pages[1]["summary"].update(previous_balance="$20,730.89", new_balance="$7,942.00")

    again = page([], previous_balance="$20,730.89", new_balance="$19,717.42")
    doc, provider = extract(user, "td", misread, text=_unlabelled_td(), summary=again)
    assert provider.asked[-1] == 0
    data = api(auth_client, doc)
    assert data["checks"]["closing_ok"] is True
    assert data["balance"]["printed_closing"] == "19717.42"


def test_a_wrong_second_answer_changes_nothing(auth_client, user) -> None:
    def misread(pages):
        pages[1]["summary"].update(previous_balance="$20,730.89", new_balance="$7,942.00")

    wrong = page([], previous_balance="$1.00", new_balance="$2.00")
    doc, _ = extract(user, "td", misread, text=_unlabelled_td(), summary=wrong)
    data = api(auth_client, doc)
    assert data["checks"]["closing_ok"] is False
    assert data["balance"]["printed_closing"] == "7942.00"


def test_model_road_amex_rewards_page_and_double_row(auth_client, user) -> None:
    """Seen with qwen2.5:7b on Amex: the rewards page was sent and its purchases read again,
    and one row came back twice. The page is no longer sent and the copy is dropped."""
    from document_intake.tests.card_fixtures import AMEX_TEXT, row

    pages = {
        1: page([]),
        2: page(
            [
                row("Nov22", "Nov22", "Use Points for Purchases", "-50.00"),
                row("Nov25", "Nov25", "PAYMENT RECEIVED - THANK YOU", "-200.00"),
                row("Nov14", "Nov17", "AIRLINE EXAMPLE CANADA", "60.00"),
                row("Nov22", "Nov23", "PHONE COMPANY PREAUTH CALGARY", "40.00"),
                row("Nov22", "Nov23", "PHONE COMPANY PREAUTH CALGARY", "40.00"),  # twice
            ]
        ),
        3: page(
            [
                row("Nov23", "Nov23", "PHONE COMPANY PREAUTH", "-5.00"),
                row("Dec9", "Dec9", "INTEREST", "2.00"),
            ]
        ),
    }
    doc = DocumentFactory(
        uploaded_by=user, content=make_pdf(AMEX_TEXT), doc_type=DocType.CREDIT_CARD_STATEMENT
    )
    provider = PageProvider(pages)
    run_extraction(doc.id, provider)
    assert provider.asked == [1, 2, 3]  # page 4 (rewards) is not sent
    data = api(auth_client, doc)
    assert len(data["debits"]) == 3
    assert data["checks"]["closing_ok"] is True
    assert any("not a transaction" in w for w in data["warnings"])


def test_model_totals_that_do_not_fit_the_balances_are_not_used() -> None:
    """Checked when the statement is shown, so a result read before this rule is fixed
    without a reprocess (seen: an RBC scan read with purchases 3,261.53 from the rate
    chart and payments 86.00, the minimum payment)."""
    from decimal import Decimal

    from document_intake.extraction import statement_processor as processor
    from document_intake.services.card_statement import _fit_model_summary

    def card_row(n: int, amount: str) -> processor.CardRow:
        return processor.CardRow(
            id=str(n), line_no=n, date=None, description="x", amount=Decimal(amount)
        )

    rows = [card_row(1, "-1000.00"), card_row(2, "25.00")]
    summary = dict.fromkeys(
        ("payments", "purchases_and_other_charges", "net_purchases", "interest"), None
    )
    summary |= {
        "payments": Decimal("40.00"),
        "purchases_and_other_charges": Decimal("975.00"),
        "interest": Decimal("25.00"),
    }
    chart = ["Purchases & Fees 19.99 $975.00"]
    fitted, dropped, notes = _fit_model_summary(
        summary, rows, Decimal("2000.00"), Decimal("1025.00"), chart
    )
    assert dropped == {"payments", "purchases_and_other_charges"}
    assert fitted["interest"] == Decimal("25.00")
    assert len(notes) == 2
    # Balances that do not add up prove nothing: the model's totals stay for the checks.
    fitted, dropped, _ = _fit_model_summary(summary, rows, Decimal("2000.00"), Decimal("9.99"), [])
    assert dropped == set()
    assert fitted["payments"] == Decimal("40.00")
