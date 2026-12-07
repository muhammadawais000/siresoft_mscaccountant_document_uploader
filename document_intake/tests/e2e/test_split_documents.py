"""Several invoices scanned into one PDF become one document each.

The pages follow the layout of a real client file (four supplier invoices, one per page);
names, numbers and amounts are invented.
"""

from __future__ import annotations

import io
from typing import Any

import pypdfium2 as pdfium
import pytest
from django.urls import reverse
from reportlab.lib.pagesizes import letter
from reportlab.pdfgen import canvas

from document_intake.extraction import page_split
from document_intake.models import AuditAction, AuditLog, DocType, Document, DocumentStatus
from document_intake.services.extraction import run_extraction
from document_intake.tests.factories import DocumentFactory
from document_intake.tests.fakes import FakeProvider


def invoice_page(number: str, day: str, total: str) -> str:
    return f"""Maple Foods Inc. Invoice
Toronto, ON M1M 1M1
Date Invoice #
2025-09-{day} {number}
Invoice To Ship To
Store 12 Maple Grill Store 12 Maple Grill
P.O. No. Terms Rep Ship Via F.O.B. Project
Due on receipt 2025-09-{day} 1- Product Sales
Item Description Quantity U/M Price Each Amount
Marinate Marinate (Pail) 4 95.00 380.00
Falafel Falafel / Kg 28 8.50 238.00
Sales Tax Summary
Total Tax 0.00
Payments/Credits $0.00
Total
Phone # 905-555-0100 ${total}
GST/HST No. 800000000 Balance Due ${total}
"""


FOUR = [
    invoice_page("P10321", "15", "829.50"),
    invoice_page("P10265", "08", "1,125.50"),
    invoice_page("P10210", "01", "955.50"),
    invoice_page("P10154", "25", "1,322.50"),
]


# ------------------------------------------------------------------ which pages go together


def test_four_invoices_one_per_page_are_four_documents() -> None:
    assert page_split.page_groups(FOUR) == [[1], [2], [3], [4]]


def test_the_invoice_number_is_read_below_its_label() -> None:
    assert page_split.invoice_number(FOUR[0]) == "P10321"
    assert page_split.invoice_number("Invoice No: INV-20391 Date 2025-01-02") == "INV-20391"
    assert page_split.invoice_number("Thank you") == ""


def test_an_invoice_over_two_pages_stays_one_document() -> None:
    first = """Maple Foods Inc. Invoice
Invoice # P10400
Item Description Qty Price Line Total
Marinate 4 95.00 380.00
Falafel 28 8.50 238.00"""
    second = """Maple Foods Inc. Invoice  Page 2 of 2
Invoice # P10400
Souvlaki 2 16.00 32.00
Total $650.00"""
    assert page_split.page_groups([first, second]) == [[1, 2]]


def test_a_page_repeating_the_invoice_number_is_not_a_new_invoice() -> None:
    first = "Invoice # P10500\nItems 100.00\nPage total 100.00"
    second = "Invoice # P10500\nItems 50.00\nTotal 150.00"
    assert page_split.page_groups([first, second]) == [[1, 2]]


def test_a_new_invoice_over_two_pages_follows_a_one_page_invoice() -> None:
    first = "Maple Foods Inc. Invoice\nInvoice # P10600\nMarinate 4 95.00 380.00"
    second = "Maple Foods Inc. Invoice\nInvoice # P10600\nTotal $650.00"
    assert page_split.page_groups([FOUR[0], first, second]) == [[1], [2, 3]]


def test_terms_printed_on_the_back_belong_to_the_invoice() -> None:
    terms = "Terms and conditions: this invoice is payable on receipt. Interest 2% a month."
    assert page_split.page_groups([FOUR[0], terms, FOUR[1]]) == [[1, 2], [3]]


def test_a_total_column_heading_is_not_a_total() -> None:
    assert not page_split.has_total("Item Description Qty Price Total\nMarinate 4 95.00 380.00")
    assert page_split.has_total("Balance Due $829.50")
    assert page_split.has_total("Total\n$829.50")


# ------------------------------------------------------------------ end to end


def pdf(pages: list[str]) -> bytes:
    out = io.BytesIO()
    sheet = canvas.Canvas(out, pagesize=letter)
    for text in pages:
        for i, line in enumerate(text.splitlines()):
            sheet.drawString(40, 750 - 16 * i, line)
        sheet.showPage()
    sheet.save()
    return out.getvalue()


def page_count(data: bytes) -> int:
    document = pdfium.PdfDocument(data)
    try:
        return len(document)
    finally:
        document.close()


ANSWER: dict[str, Any] = {
    "vendor_name": "Maple Foods Inc.",
    "invoice_number": "P10321",
    "invoice_date": "2025-09-15",
    "total": "829.50",
    "line_items": [],
}


def upload(user, pages: list[str], doc_type: str = DocType.INVOICE) -> Document:
    return DocumentFactory(
        uploaded_by=user,
        content=pdf(pages),
        doc_type=doc_type,
        original_filename="supplier invoices.pdf",
        company_name="Store 12 Maple Grill",
    )


@pytest.mark.django_db
def test_the_file_is_split_into_one_document_per_invoice(user, django_capture_on_commit_callbacks):
    parent = upload(user, FOUR)
    provider = FakeProvider(dict(ANSWER))
    with django_capture_on_commit_callbacks() as queued:
        assert run_extraction(parent.id, provider) is None
    parent.refresh_from_db()
    assert parent.status == DocumentStatus.SPLIT
    assert not parent.results.exists()
    assert provider.requests == []  # nothing was asked of the model for the whole file

    parts = list(Document.objects.filter(split_from=parent).order_by("source_first_page"))
    assert [part.original_filename for part in parts] == [
        f"supplier invoices (page {n}).pdf" for n in (1, 2, 3, 4)
    ]
    assert [(p.source_first_page, p.source_last_page) for p in parts] == [
        (n, n) for n in range(1, 5)
    ]
    for part in parts:
        assert part.status == DocumentStatus.UPLOADED
        assert (part.doc_type, part.company_name, part.uploaded_by) == (
            DocType.INVOICE,
            "Store 12 Maple Grill",
            user,
        )
        with part.file.open("rb") as fp:
            assert page_count(fp.read()) == 1
    assert len(queued) == 1  # the parts are queued once the split is saved

    actions = set(AuditLog.objects.filter(document=parent).values_list("action", flat=True))
    assert AuditAction.SPLIT in actions


@pytest.mark.django_db
def test_each_part_is_read_alone_and_not_split_again(user):
    parent = upload(user, FOUR)
    run_extraction(parent.id, FakeProvider(dict(ANSWER)))
    part = Document.objects.get(split_from=parent, source_first_page=1)
    result = run_extraction(part.id, FakeProvider(dict(ANSWER)))
    assert result is not None
    part.refresh_from_db()
    assert part.status == DocumentStatus.NEEDS_REVIEW
    assert "P10321" in result.raw_text
    assert "P10265" not in result.raw_text


@pytest.mark.django_db
def test_one_invoice_over_two_pages_is_read_as_before(user):
    first = "Maple Foods Inc. Invoice\nInvoice # P10400\nMarinate 4 95.00 380.00"
    second = "Invoice  Page 2 of 2\nInvoice # P10400\nTotal $650.00"
    document = upload(user, [first, second])
    assert run_extraction(document.id, FakeProvider(dict(ANSWER))) is not None
    assert not Document.objects.filter(split_from=document).exists()


@pytest.mark.django_db
def test_statements_are_never_split(user):
    document = upload(user, FOUR, doc_type=DocType.BANK_STATEMENT)
    from document_intake.services import splitting

    assert splitting.parts_of(document, DocType.BANK_STATEMENT, "--- Page 1 ---\nx") == []


@pytest.mark.django_db
def test_the_setting_turns_splitting_off(user, settings):
    settings.DOCUMENT_INTAKE = {**settings.DOCUMENT_INTAKE, "SPLIT_MULTI_DOCUMENT_PDFS": False}
    document = upload(user, FOUR)
    assert run_extraction(document.id, FakeProvider(dict(ANSWER))) is not None
    assert not Document.objects.filter(split_from=document).exists()


# ------------------------------------------------------------------ the list and review pages


@pytest.mark.django_db
def test_the_list_shows_each_invoice_with_its_date(client, user):
    parent = upload(user, FOUR)
    run_extraction(parent.id, FakeProvider(dict(ANSWER)))
    for part in Document.objects.filter(split_from=parent):
        day = {1: "2025-09-15", 2: "2025-09-08", 3: "2025-09-01", 4: "2025-08-25"}
        run_extraction(
            part.id,
            FakeProvider({**ANSWER, "invoice_date": day[part.source_first_page or 0]}),
        )
    client.force_login(user)
    page = client.get(reverse("document_intake:document-list")).content.decode()
    assert '<th scope="col" class="num">Date</th>' in page
    for day in ("2025-09-15", "2025-09-08", "2025-09-01", "2025-08-25"):
        assert f'<td class="num">{day}</td>' in page
    assert "Page 2 of supplier invoices.pdf" in page
    assert "4 documents found in this file, each listed on its own" in page
    assert "Split into documents" in page


@pytest.mark.django_db
def test_the_review_pages_link_the_file_and_its_parts(client, user):
    parent = upload(user, FOUR)
    run_extraction(parent.id, FakeProvider(dict(ANSWER)))
    part = Document.objects.get(split_from=parent, source_first_page=3)
    client.force_login(user)
    review = reverse("document_intake:document-review", args=[parent.pk])
    page = client.get(review).content.decode()
    assert "This file holds 4 separate documents" in page
    assert "supplier invoices (page 3).pdf" in page
    page = client.get(reverse("document_intake:document-review", args=[part.pk])).content.decode()
    assert "Page 3 of" in page
    assert review in page


@pytest.mark.django_db
def test_the_api_names_the_file_a_part_came_from(auth_client, user):
    parent = upload(user, FOUR)
    run_extraction(parent.id, FakeProvider(dict(ANSWER)))
    part = Document.objects.get(split_from=parent, source_first_page=2)
    data = auth_client.get(reverse("document_intake_api:document-detail", args=[part.pk])).json()
    assert (data["split_from"], data["source_first_page"], data["source_last_page"]) == (
        str(parent.pk),
        2,
        2,
    )
    assert auth_client.get(reverse("document_intake_api:document-detail", args=[parent.pk])).json()[
        "status"
    ] == ("split")
