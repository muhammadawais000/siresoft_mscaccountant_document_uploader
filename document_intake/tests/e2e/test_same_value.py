"""Same-value entries: the operator decides (specification, section 8), and the exports of
section 10. Names and amounts are invented; the statement is the specification's example."""

from __future__ import annotations

import copy
import csv
import io
import json
from decimal import Decimal

import pytest
from django.test import Client
from django.urls import reverse

from document_intake.exceptions import ApprovalBlocked
from document_intake.models import (
    AuditAction,
    AuditLog,
    DocType,
    DocumentStatus,
    ExtractedLine,
    SameValueDecision,
)
from document_intake.services import export, lifecycle, same_value
from document_intake.services.extraction import run_extraction
from document_intake.tests.factories import DocumentFactory
from document_intake.tests.fakes import RECEIPT, FakeProvider
from document_intake.tests.unit.test_sources import statement_pdf

pytestmark = pytest.mark.django_db

# Section 4.3: two real ATM withdrawals of 200.00 on the same day; each printed balance
# shows its own withdrawal.
STATEMENT = {
    "institution_name": "Sample Bank",
    "account_last4": "4821",
    "statement_period_start": "2026-11-01",
    "statement_period_end": "2026-11-30",
    "currency": "CAD",
    "opening_balance": "5000.00",
    "closing_balance": "9035.00",
    "transactions": [
        {"date": "2026-11-01", "description": "Salary - ABC Ltd", "debit": None,
         "credit": "3500.00", "balance": "8500.00"},
        {"date": "2026-11-03", "description": "Electricity bill", "debit": "250.00",
         "credit": None, "balance": "8250.00"},
        {"date": "2026-11-05", "description": "ATM withdrawal", "debit": "200.00",
         "credit": None, "balance": "8050.00"},
        {"date": "2026-11-05", "description": "ATM withdrawal", "debit": "200.00",
         "credit": None, "balance": "7850.00"},
        {"date": "2026-11-08", "description": "Transfer in - Client X", "debit": None,
         "credit": "1200.00", "balance": "9050.00"},
        {"date": "2026-11-10", "description": "Bank service fee", "debit": "15.00",
         "credit": None, "balance": "9035.00"},
    ],
}  # fmt: skip

# One ATM withdrawal that the reading copied twice: row 4 repeats row 3, printed balance
# included, and the statement's balances only work with one of them.
COPIED = copy.deepcopy(STATEMENT)
COPIED["closing_balance"] = "9235.00"
COPIED["transactions"][3]["balance"] = "8050.00"
COPIED["transactions"][4]["balance"] = "9250.00"
COPIED["transactions"][5]["balance"] = "9235.00"


def extracted(user, data=STATEMENT, doc_type=DocType.BANK_STATEMENT, **kwargs):
    doc = DocumentFactory(uploaded_by=user, content=statement_pdf(), doc_type=doc_type, **kwargs)
    run_extraction(doc.id, FakeProvider(copy.deepcopy(data)))
    doc.refresh_from_db()
    return doc


def the_question(doc) -> SameValueDecision:
    [decision] = same_value.open_decisions(doc)
    return decision


def line(doc, line_no) -> ExtractedLine:
    return doc.latest_result().lines.get(line_no=line_no)


def no_balances(rows: list[dict]) -> dict:
    data = copy.deepcopy(STATEMENT)
    data.update(opening_balance=None, closing_balance=None, transactions=rows)
    return data


def row(day: str, text: str, debit: str | None = None, credit: str | None = None) -> dict:
    return {"date": day, "description": text, "debit": debit, "credit": credit, "balance": None}


# ------------------------------------------------------------------ within one statement


def test_real_transactions_of_the_same_amount_are_not_duplicates(user) -> None:
    """Two ATM withdrawals on one day: the balance shows both, so nothing is asked."""
    doc = extracted(user)
    assert same_value.open_decisions(doc) == []
    assert lifecycle.approve(doc, user).status == DocumentStatus.APPROVED


def test_the_same_amount_on_other_days_or_payees_is_not_asked(user) -> None:
    data = no_balances(
        [
            row("2026-11-01", "Monthly fee", "4.00"),
            row("2026-11-02", "Monthly fee", "4.00"),  # another day
            row("2026-11-02", "Coffee shop", "4.00"),  # another payee
        ]
    )
    assert same_value.open_decisions(extracted(user, data)) == []


def test_a_row_the_reading_copied_is_a_possible_duplicate(user) -> None:
    doc = extracted(user, COPIED)
    decision = the_question(doc)
    assert decision.kind == "within_document"
    assert (decision.amount, decision.side) == (Decimal("200.00"), "out")
    assert [entry["line_no"] for entry in decision.entries] == [3, 4]
    assert decision.status == "pending"
    assert decision.choice == ""  # nothing chosen for the operator
    assert same_value.message(decision) == (
        "Lines 3 and 4 look like the same transaction: same date, description and amount "
        "(200.00), and the balance does not show them as separate transactions. Please "
        "choose which to keep."
    )
    assert same_value.kind_label(decision) == "Possible duplicate in this statement"
    assert decision.decision_id == f"DUP-{decision.created_at:%Y}-{decision.number:06d}"
    assert not line(doc, 4).excluded_by_operator  # nothing is decided by the system


def test_without_balances_the_same_transaction_twice_is_asked(user) -> None:
    data = no_balances(
        [
            row("2026-11-05", "ATM withdrawal", "200.00"),
            row("2026-11-05", "atm  withdrawal", "200.00"),
        ]
    )
    assert len(same_value.open_decisions(extracted(user, data))) == 1


def test_approval_waits_for_the_answer_and_cannot_be_overridden(user, staff_user) -> None:
    doc = extracted(user, COPIED)
    with pytest.raises(ApprovalBlocked, match="same-value"):
        lifecycle.approve(doc, staff_user, acknowledge_errors=True)


def test_review_later_still_holds_the_document(user, staff_user) -> None:
    doc = extracted(user, COPIED)
    same_value.decide(the_question(doc), staff_user, "review_later")
    with pytest.raises(ApprovalBlocked):
        lifecycle.approve(doc, staff_user)


def test_keep_a_only_excludes_the_copy_without_deleting_it(user, staff_user) -> None:
    doc = extracted(user, COPIED)
    codes = {issue.rule_code for issue in doc.latest_result().issues.all()}
    assert "balance_mismatch" in codes  # the copy spoils the closing balance
    decision = same_value.decide(the_question(doc), staff_user, same_value.KEEP_A)
    copy_row = line(doc, 4)
    assert copy_row.excluded_by_operator
    assert copy_row.is_deleted is False
    assert "Excluded by operator" in copy_row.status_reason
    assert decision.balance_check_after_choice == "Reconciled"
    codes = {issue.rule_code for issue in doc.latest_result().issues.all()}
    assert "balance_mismatch" not in codes
    record = AuditLog.objects.filter(action=AuditAction.SAME_VALUE).get()
    assert record.metadata["choice"] == "keep_a"
    assert record.metadata["entries_compared"] == ["Line 3", "Line 4"]
    assert record.metadata["decision_id"] == decision.decision_id
    assert record.metadata["balance_check_after_choice"] == "Reconciled"
    assert lifecycle.approve(doc, staff_user).status == DocumentStatus.APPROVED


def test_keep_both_is_recorded_as_not_reconciled(user, staff_user) -> None:
    doc = extracted(user, COPIED)
    decision = same_value.decide(the_question(doc), staff_user, same_value.KEEP_BOTH)
    assert decision.balance_check_after_choice == "Not reconciled"
    assert not line(doc, 4).excluded_by_operator


def test_the_prompt_says_which_choices_reconcile(user) -> None:
    outcomes = same_value.balance_outcomes(the_question(extracted(user, COPIED)))
    assert outcomes == {"keep_a": True, "keep_b": True, "keep_both": False}
    assert same_value.balance_note(outcomes) == (
        "The statement balance only matches when one of the two rows is kept."
    )


def test_three_copies_are_settled_by_ticking_the_one_to_keep(user, staff_user) -> None:
    data = copy.deepcopy(COPIED)
    data["transactions"].insert(3, copy.deepcopy(data["transactions"][2]))
    data["closing_balance"], data["transactions"][-1]["balance"] = "9235.00", "9235.00"
    doc = extracted(user, data)
    decision = the_question(doc)
    assert same_value.choices_for(decision) == [("keep_selected", "Keep the ticked entries", True)]
    keys = [entry["key"] for entry in decision.entries]
    with pytest.raises(same_value.DecisionError):
        same_value.decide(decision, staff_user, same_value.KEEP_SELECTED, keep=[])
    same_value.decide(decision, staff_user, same_value.KEEP_SELECTED, keep=[keys[0]])
    excluded = doc.latest_result().lines.filter(excluded_by_operator=True)
    assert [item.line_no for item in excluded] == [4, 5]
    codes = {issue.rule_code for issue in doc.latest_result().issues.all()}
    assert "balance_mismatch" not in codes


def test_opposite_sides_are_not_flagged_unless_the_setting_says_so(
    user, other_user, settings
) -> None:
    data = no_balances(
        [row("2026-11-05", "Correction", "50.00"), row("2026-11-05", "Correction", None, "50.00")]
    )
    assert same_value.open_decisions(extracted(user, data)) == []
    settings.DOCUMENT_INTAKE = {**settings.DOCUMENT_INTAKE, "SAME_VALUE_OPPOSITE_SIDES": True}
    # Another client: the first statement is not compared with this one.
    assert len(same_value.open_decisions(extracted(other_user, data))) == 1


def test_a_second_upload_of_the_same_statement_asks_for_every_line(user) -> None:
    extracted(user)
    again = extracted(user)  # a different file with the same transactions
    kinds = [decision.kind for decision in same_value.open_decisions(again)]
    assert kinds == ["across_documents"] * 6


def test_the_rule_can_be_turned_off(user, settings) -> None:
    settings.DOCUMENT_INTAKE = {**settings.DOCUMENT_INTAKE, "SAME_VALUE_CHECK": False}
    assert same_value.open_decisions(extracted(user, COPIED)) == []


def test_editing_an_amount_away_retires_the_question(user, staff_user) -> None:
    from document_intake.services import review

    doc = extracted(user, COPIED)
    decision = the_question(doc)
    review.edit_line(doc, line(doc, 4).pk, {"debit": Decimal("201.00")}, staff_user)
    decision.refresh_from_db()
    assert decision.active is False  # kept for audit
    assert same_value.open_decisions(doc) == []


def test_a_new_extraction_asks_again(user, staff_user) -> None:
    doc = extracted(user, COPIED)
    same_value.decide(the_question(doc), staff_user, same_value.KEEP_A)
    lifecycle.queue_reprocess(doc, staff_user)
    run_extraction(doc.id, FakeProvider(copy.deepcopy(COPIED)))
    doc.refresh_from_db()
    assert len(same_value.open_decisions(doc)) == 1
    assert SameValueDecision.objects.count() == 2


def test_a_question_asked_by_the_earlier_rule_goes_away(user, staff_user) -> None:
    """Documents read before this change were asked about equal amounts alone. Opening the
    review page, or approving, checks those questions again with the current rule."""
    doc = extracted(user)
    result = doc.latest_result()
    entries = [
        entry
        for entry in same_value._entries(
            doc, doc.effective_doc_type, {}, list(result.lines.all()), this=True
        )
        if entry["amount"] == "200.00"
    ]
    same_value._create(
        result, same_value.Finding("within_document", Decimal("200.00"), "out", entries)
    )
    assert len(same_value.open_decisions(doc)) == 1
    assert lifecycle.approve(doc, staff_user).status == DocumentStatus.APPROVED
    assert SameValueDecision.objects.get().active is False  # kept for audit


# ------------------------------------------------------------------ across documents


def receipt(total: str, day: str, **changes) -> dict:
    return {**copy.deepcopy(RECEIPT), "total": total, "invoice_date": day, "subtotal": None,
            "hst": None, "line_items": [], **changes}  # fmt: skip


def test_a_receipt_with_the_amount_of_a_bank_withdrawal_asks(user, staff_user) -> None:
    extracted(user)  # the statement is in the system
    doc = extracted(user, receipt("250.00", "2026-11-04"), DocType.RECEIPT)
    decision = the_question(doc)
    assert decision.kind == "across_documents"
    other, mine = decision.entries
    assert (other["this_document"], other["line_no"], other["description"]) == (
        False,
        2,
        "Electricity bill",
    )
    assert mine["this_document"]
    assert mine["side"] == "out"
    # Entry A is in another document: it can only be excluded there.
    assert same_value.choices_for(decision) == [
        ("keep_a", "Keep Entry A only", True),
        ("keep_b", "Keep Entry B only", False),
        ("keep_both", "Keep both", True),
    ]
    with pytest.raises(same_value.DecisionError):
        same_value.decide(decision, staff_user, same_value.KEEP_B)


def test_keeping_the_statement_entry_marks_the_receipt_a_duplicate(user, staff_user) -> None:
    statement = extracted(user)
    doc = extracted(user, receipt("250.00", "2026-11-04"), DocType.RECEIPT)
    same_value.decide(the_question(doc), staff_user, same_value.KEEP_A)
    doc.refresh_from_db()
    assert doc.status == DocumentStatus.DUPLICATE
    assert doc.duplicate_of == statement


def test_outside_the_date_window_nothing_is_asked(user) -> None:
    extracted(user)
    assert (
        same_value.open_decisions(extracted(user, receipt("250.00", "2026-11-20"), DocType.RECEIPT))
        == []
    )


def test_other_clients_documents_are_not_compared(user, other_user) -> None:
    extracted(other_user)
    assert (
        same_value.open_decisions(extracted(user, receipt("250.00", "2026-11-04"), DocType.RECEIPT))
        == []
    )


def test_the_same_pair_is_asked_once(user) -> None:
    from document_intake.services.validation import validate_result

    statement = extracted(user)
    extracted(user, receipt("250.00", "2026-11-04"), DocType.RECEIPT)
    validate_result(statement.latest_result())  # the statement is checked again later
    # The receipt already asks about this pair; the statement does not ask again.
    assert same_value.open_decisions(statement) == []


def test_the_same_receipt_number_is_a_strong_warning(user) -> None:
    first = receipt("80.00", "2026-10-01", invoice_number="R-1001")
    extracted(user, first, DocType.RECEIPT)
    doc = extracted(user, receipt("95.00", "2026-10-20", invoice_number="r 1001"), DocType.RECEIPT)
    decision = the_question(doc)
    assert (decision.kind, decision.strong) == ("document_number", True)
    assert "same number (r 1001)" in same_value.message(decision)


def test_the_same_file_uploaded_twice_asks(user, settings) -> None:
    settings.DOCUMENT_INTAKE = {**settings.DOCUMENT_INTAKE, "SKIP_EXTRACTION_FOR_DUPLICATES": False}
    first = extracted(user)
    second = extracted(user, duplicate_of=first)
    kinds = sorted(d.kind for d in same_value.open_decisions(second))
    assert "same_file" in kinds


# ------------------------------------------------------------------ review page and API


@pytest.fixture
def client_of(staff_user):
    client = Client()
    client.force_login(staff_user)
    return client


def test_the_review_page_shows_the_prompt_and_the_answer_works(client_of, user) -> None:
    doc = extracted(user, COPIED)
    page = client_of.get(reverse("document_intake:document-review", args=[doc.pk])).content.decode()
    assert "Lines 3 and 4 look like the same transaction" in page
    assert "Possible duplicate \u2013 ask" in page
    assert "Possible duplicate in this statement" in page
    assert "Keep Entry A only" in page
    assert "Review later" in page
    assert "Debit (Out)" in page
    assert "Credit (In)" in page
    decision = the_question(doc)
    response = client_of.post(
        reverse("document_intake:decide-same-value", args=[doc.pk, decision.pk]),
        {"choice": "keep_b"},
        HTTP_HX_REQUEST="true",
    )
    assert response.status_code == 200
    assert "Excluded by operator" in response.content.decode()
    assert line(doc, 3).excluded_by_operator
    assert not line(doc, 4).excluded_by_operator


def test_the_api_lists_and_answers_the_question(staff_user) -> None:
    from rest_framework.test import APIClient

    auth_client = APIClient()
    auth_client.force_authenticate(staff_user)
    doc = extracted(staff_user, COPIED)
    url = reverse("document_intake_api:document-result", kwargs={"pk": doc.pk})
    body = auth_client.get(url).json()
    [question] = body["same_value_decisions"]
    assert question["status"] == "pending"
    assert question["choices"] == ["keep_a", "keep_b", "keep_both"]
    answer = auth_client.post(
        reverse(
            "document_intake_api:document-same-value",
            kwargs={"pk": doc.pk, "decision_id": question["id"]},
        ),
        {"choice": "keep_both"},
        format="json",
    )
    assert answer.status_code == 200
    assert answer.json()["same_value_decisions"][0]["choice"] == "keep_both"


# ------------------------------------------------------------------ exports (section 10)


def approved(user, staff_user, choice=same_value.KEEP_A):
    doc = extracted(user, COPIED)
    same_value.decide(the_question(doc), staff_user, choice)
    return lifecycle.approve(doc, staff_user, acknowledge_errors=True)


def test_common_records_balance_and_list_excluded_rows(user, staff_user) -> None:
    doc = approved(user, staff_user)
    found = export.records(doc, doc.latest_result())
    debit = sum(Decimal(r["debit"] or 0) for r in found if r["review_status"] == "approved")
    credit = sum(Decimal(r["credit"] or 0) for r in found if r["review_status"] == "approved")
    assert debit == credit
    excluded = [r for r in found if r["review_status"] == "excluded_by_operator"]
    assert {r["line"] for r in excluded} == {4}
    first = found[0]
    assert (first["document_type"], first["account"], first["debit"], first["currency"]) == (
        "bank_statement",
        "Bank",
        "3500.00",
        "CAD",
    )
    assert 0 < first["confidence"] <= 1
    assert len({r["transaction_id"] for r in found}) == len(found)


def test_export_layouts(user, staff_user) -> None:
    doc = approved(user, staff_user)
    name, text = export.export_csv(doc, staff_user, "bank3")
    doc.refresh_from_db()  # now exported
    rows = list(csv.reader(io.StringIO(text)))
    assert name.endswith("-bank3.csv")
    assert rows[0] == ["Date", "Description", "Amount"]
    assert ["2026-11-03", "Electricity bill", "-250.00"] in rows
    assert len(rows) == 1 + 5  # the excluded withdrawal is left out
    _, text = export.export_csv(doc, staff_user, "bank4")
    assert ["2026-11-01", "Salary - ABC Ltd", "", "3500.00"] in list(csv.reader(io.StringIO(text)))
    name, text = export.export_csv(doc, staff_user, "records_json")
    assert name.endswith("-records.json")
    assert len(json.loads(text)["records"]) == 12
    _, text = export.export_csv(doc, staff_user)
    assert len(list(csv.reader(io.StringIO(text)))) == 1 + 5
    with pytest.raises(lifecycle.InvalidTransition):
        export.export_csv(doc, staff_user, "xml")


def test_a_receipt_exports_its_journal_lines(user, staff_user) -> None:
    doc = extracted(user, RECEIPT, DocType.RECEIPT)
    for decision in same_value.open_decisions(doc):  # pragma: no cover - none expected
        same_value.decide(decision, staff_user, same_value.KEEP_BOTH)
    doc = lifecycle.approve(doc, staff_user, acknowledge_errors=True)
    found = export.records(doc, doc.latest_result())
    assert [(r["account"], r["debit"], r["credit"]) for r in found] == [
        ("Uncategorized Expense", "100.00", ""),
        ("Input Tax", "13.00", ""),
        ("Credit Card", "", "113.00"),
    ]
    assert found[1]["tax_amount"] == "13.00"
    assert found[1]["tax_rate"] == "0.1300"
    assert {r["counterparty"] for r in found} == {"Hardware Store"}
