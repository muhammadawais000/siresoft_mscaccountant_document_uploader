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


# ------------------------------------------------------------------ page counts (second file)

# A wholesaler's invoices: some on one page, some on two (items, then the totals block on
# "Page 2 of 2"), and a back-order list after one of them. OCR put every total's label and
# amount on lines of their own, so only the page counts tell the invoices apart.
HEAD = """SALES .IVOICE
Invoice To Ship To Date SO No. Terms
Store 12 Maple Grill 2025/08/25 10100001 7 Days
Invoice Picker Customer
HST No.
10100002
1 BEV1 1.00 12X473ml Mango Nectar 14.99 0.00 14.99 14.99 T
Total Quantity: 1 Beverages
"""
FOOT = """Balance due as on date :
Sub Total :
Grand Total :
CAD 4,101.51
CAD 850.71
CAD 869.29
"""
BACK_ORDER = "BACK ORDER LIST\n1 WTR1 4 3 1 40X500ml Water\nTotal Quantity: 3 Water"


def test_page_counts_split_invoices_when_ocr_parts_totals_from_amounts() -> None:
    one_page = HEAD + FOOT + "Page 1 of 1"
    second_page = FOOT + "Page 2 of 2"
    pages = [one_page, one_page, BACK_ORDER, HEAD, second_page, HEAD, second_page]
    assert page_split.page_groups(pages) == [[1], [2, 3], [4, 5], [6, 7]]


def test_a_back_order_list_with_its_own_page_count_stays_with_the_invoice() -> None:
    one_page = HEAD + FOOT + "Page 1 of 1"
    pages = [one_page, BACK_ORDER + "\nPage 1 of 1", one_page]
    assert page_split.page_groups(pages) == [[1, 2], [3]]


def test_page_counts() -> None:
    assert page_split.page_of("Page 2 of 2") == (2, 2)
    assert page_split.page_of("PAGE 1/3") == (1, 3)
    assert page_split.page_of("Page 4 of 2") is None
    assert page_split.first_page("Page 1 of 2")
    assert page_split.last_page("Page 1 of 1")


def test_a_total_label_on_a_line_with_other_words_still_counts() -> None:
    assert page_split.has_total("Balance due as on date : Grand Total :\nCAD 869.29")


# ------------------------------------------------------------------ split again


@pytest.mark.django_db
def test_split_again_replaces_the_parts(user):
    from document_intake.services import lifecycle

    parent = upload(user, FOUR)
    run_extraction(parent.id, FakeProvider(dict(ANSWER)))
    old = set(Document.objects.filter(split_from=parent).values_list("pk", flat=True))
    lifecycle.queue_reprocess(parent, user)
    parent.refresh_from_db()
    assert parent.status == DocumentStatus.UPLOADED
    assert not Document.objects.filter(pk__in=old).exists()  # soft deleted, audited
    assert AuditLog.objects.filter(document_id__in=old, action=AuditAction.DELETE).count() == 4
    run_extraction(parent.id, FakeProvider(dict(ANSWER)))
    new = Document.objects.filter(split_from=parent)
    assert new.count() == 4
    assert not set(new.values_list("pk", flat=True)) & old


@pytest.mark.django_db
def test_a_file_with_an_approved_part_is_not_split_again(user):
    from document_intake.exceptions import InvalidTransition
    from document_intake.services import lifecycle

    parent = upload(user, FOUR)
    run_extraction(parent.id, FakeProvider(dict(ANSWER)))
    Document.objects.filter(split_from=parent, source_first_page=1).update(
        status=DocumentStatus.APPROVED
    )
    with pytest.raises(InvalidTransition, match="cannot be split again"):
        lifecycle.queue_reprocess(parent, user)
    parent.refresh_from_db()
    assert parent.status == DocumentStatus.SPLIT
    assert Document.objects.filter(split_from=parent).count() == 4


@pytest.mark.django_db
def test_the_review_page_offers_split_again(client, staff_user):
    parent = upload(staff_user, FOUR)
    run_extraction(parent.id, FakeProvider(dict(ANSWER)))
    client.force_login(staff_user)
    page = client.get(reverse("document_intake:document-review", args=[parent.pk]))
    assert "Split again" in page.content.decode()


def test_the_inspect_command_shows_the_split(tmp_path) -> None:
    from django.core.management import call_command

    path = tmp_path / "invoices.pdf"
    path.write_bytes(pdf(FOUR))
    out = io.StringIO()
    call_command("inspect_split", str(path), stdout=out)
    text = out.getvalue()
    assert "Read from: PDF text layer" in text
    assert "invoice number: P10265" in text
    assert "Result: 4 documents: page 1, page 2, page 3, page 4" in text


def scanned_page(number: str, total: str, label: str = "Invoice #") -> str:
    """How OCR set out such a page: boxes on one row become one line, and a slightly
    lower amount gets a line of its own."""
    return f"""Maple Foods Inc. Invoice
Date {label}
2025-09-15 {number}
Invoice To Ship To
Item Description Quantity U/M Price Each Amount
Marinate Marinate (Pail) 4 95.00 380.00
Sales Tax Summary
Total Tax
0.00
Payments/Credits $0.00
Phone # 905-555-0100 Total
${total}
GST/HST No. 800000000 Balance Due
${total}
"""


def test_a_total_whose_amount_sits_a_little_lower_counts() -> None:
    assert page_split.has_total(scanned_page("P10321", "829.50"))
    assert not page_split.has_total("Item Description Qty Price Total\nMarinate 4 95.00 380.00")


def test_another_invoice_number_starts_a_document_when_ocr_missed_the_totals() -> None:
    # A pen circle over the amounts: OCR read no total on the first two pages.
    blotted = [
        scanned_page(number, "829.50").replace("$829.50", "S8Z9.5O")
        for number in ("P10321", "P10265")
    ]
    assert not page_split.has_total(blotted[0])
    pages = [*blotted, scanned_page("P10210", "955.50"), scanned_page("P10154", "1,322.50")]
    assert page_split.page_groups(pages) == [[1], [2], [3], [4]]


def test_a_pen_line_through_the_label_still_gives_the_number() -> None:
    assert page_split.invoice_number(scanned_page("P10321", "829.50", "/nvoice #")) == "P10321"


def test_a_totals_block_ends_an_invoice_even_without_readable_amounts() -> None:
    # Page 1: the pen crossed the amounts and the invoice number ("/P10321").
    first = scanned_page("/P10321", "829.50", "/nvoice #").replace("$829.50", "S8Z9.5O")
    first = first.replace("Total Tax\n0.00", "Total Tax\nO.OO")
    assert not page_split.has_total(first)
    assert page_split.invoice_number(first) == "P10321"
    pages = [first, scanned_page("P10265", "1,125.50"), scanned_page("P10210", "955.50")]
    assert page_split.page_groups(pages) == [[1], [2], [3]]
    no_number = first.replace("/P10321", "")
    assert page_split.page_groups([no_number, *pages[1:]]) == [[1], [2], [3]]


def test_an_items_page_without_a_totals_block_does_not_end_the_invoice() -> None:
    assert not page_split.ends_document(HEAD)  # "Total Quantity" is not a totals block


# A meat supplier's invoices, one per page, each with a pen circle over the invoice number
# and the total. Tesseract read the printed labels but not, on most pages, the number or
# the amount: the header block alone must tell the invoices apart.
def header_page(number: str, total: str) -> str:
    return f"""INVOICE
NORTHFIELD MEATS LTD.
BILL TO INVOICE # {number}
Cedar Grill INVOICE DATE 31/08/2025
QTY DESCRIPTION UNIT PRICE AMOUNT
100 4 Boxes Chicken 10.70 1,070.00
TOTAL {total}
TERMS & CONDITIONS
Payment is due on delivery.
"""


def test_a_header_block_starts_an_invoice_when_number_and_total_are_not_read() -> None:
    blotted = header_page("", "")  # neither the number nor the amount read
    assert not page_split.has_total(blotted)
    assert page_split.invoice_number(blotted) == ""
    assert page_split.header_block(blotted)
    pages = [
        header_page("", "$1,070.00"),
        header_page("19185", ""),
        header_page("19144", ""),
        blotted,
        blotted,
        blotted,
        header_page("19028", "$535.00"),
    ]
    assert page_split.page_groups(pages) == [[n] for n in range(1, 8)]


def test_a_header_block_repeating_the_number_is_the_same_invoice() -> None:
    first = header_page("19185", "")
    second = header_page("19185", "$802.50")
    assert page_split.page_groups([first, second]) == [[1, 2]]


def test_a_later_page_with_the_header_is_the_same_invoice() -> None:
    first = header_page("", "")
    second = header_page("", "$802.50") + "Page 2 of 2"
    assert not page_split.header_block(second)
    assert page_split.page_groups([first, second]) == [[1, 2]]


def test_terms_on_the_back_are_not_a_header_block() -> None:
    terms = "Terms: this invoice is payable on receipt. Invoice date is the date of delivery."
    assert not page_split.header_block(terms)
    pages = [header_page("19185", "$802.50"), terms, header_page("19144", "$535.00")]
    assert page_split.page_groups(pages) == [[1, 2], [3]]


def test_the_ocr_resolution_comes_from_the_environment(monkeypatch) -> None:
    import importlib

    from config.settings import base

    monkeypatch.setenv("INTAKE_OCR_DPI", "200")
    try:
        assert importlib.reload(base).DOCUMENT_INTAKE["OCR_DPI"] == 200
    finally:
        monkeypatch.delenv("INTAKE_OCR_DPI")
        importlib.reload(base)
