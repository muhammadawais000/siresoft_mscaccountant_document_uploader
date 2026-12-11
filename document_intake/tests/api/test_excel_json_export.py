"""Excel and JSON of a document's data, and "Send to portal", at any status with data."""

# The XML read here is the app's own .xlsx output, not outside input.
# ruff: noqa: S314

from __future__ import annotations

import io
import json
import re
import zipfile
from unittest.mock import patch
from xml.etree import ElementTree

import httpx
import pytest
from django.urls import reverse

from document_intake.models import AuditAction, AuditLog, DocType, DocumentStatus
from document_intake.services import xlsx
from document_intake.tests.api.test_review_api import extracted, url
from document_intake.tests.factories import DocumentFactory
from document_intake.tests.fakes import RECEIPT

pytestmark = pytest.mark.django_db
S = DocumentStatus
NS = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
PORTAL = "https://portal.example.test/api/intake-documents/"


def sheets(content: bytes) -> dict[str, list[list[str]]]:
    """Each sheet's rows as text, read back from the .xlsx file."""
    package = zipfile.ZipFile(io.BytesIO(content))
    book = ElementTree.fromstring(package.read("xl/workbook.xml"))
    names = [sheet.get("name") for sheet in book.find("m:sheets", NS)]
    found = {}
    for n, name in enumerate(names, 1):
        root = ElementTree.fromstring(package.read(f"xl/worksheets/sheet{n}.xml"))
        rows = []
        for row in root.iter(f"{{{NS['m']}}}row"):
            cells = []
            for cell in row:
                text = cell.find("m:is/m:t", NS)
                value = cell.find("m:v", NS)
                cells.append(text.text if text is not None else value.text)
            rows.append(cells)
        found[name] = rows
    return found


# ------------------------------------------------------------------ Excel


def test_excel_of_a_bank_statement_before_approval(staff_client, user) -> None:
    doc = extracted(user)
    assert doc.status == S.NEEDS_REVIEW
    response = staff_client.get(url("export-xlsx", doc))
    assert response.status_code == 200
    assert response["Content-Type"] == xlsx_type()
    assert response["Content-Disposition"].startswith("attachment")
    found = sheets(response.content)
    assert list(found) == ["Transactions", "Summary", "Journal", "Issues"]
    assert ["Review status", "pending"] in found["Summary"]
    assert ["Company", "Not provided"] in found["Summary"]
    # The bank's side in its own words; debit and credit are the company's (Journal).
    assert {"Withdrawal", "Deposit"} <= set(found["Transactions"][0])
    assert not {"Debit", "Credit"} & set(found["Transactions"][0])
    assert {"debit", "credit"} <= set(found["Journal"][0])
    header, *rows = found["Transactions"]
    assert header[:3] == ["Line", "Date", "Description"] or "Description" in header
    assert any("Rent" in row for row in rows)
    assert any("1500.00" in row for row in rows)  # a number cell, shown with 2 decimals
    doc.refresh_from_db()
    assert doc.status == S.NEEDS_REVIEW  # the Excel download changes no status
    entry = AuditLog.objects.filter(document=doc, action=AuditAction.EXPORT).get()
    assert entry.metadata["format"] == "xlsx"


def test_excel_of_an_invoice_has_its_line_items(staff_client, user) -> None:
    doc = extracted(user, data=RECEIPT, doc_type=DocType.RECEIPT)
    found = sheets(staff_client.get(url("export-xlsx", doc)).content)
    assert next(iter(found)) == "Line items"  # the file opens on the lines
    assert ["Vendor", "Hardware Store"] in found["Summary"] or any(
        "Hardware Store" in row for row in found["Summary"]
    )


def test_excel_needs_extracted_data(staff_client, user) -> None:
    doc = DocumentFactory(uploaded_by=user, status=S.UPLOADED)
    assert staff_client.get(url("export-xlsx", doc)).status_code == 409


def test_a_client_cannot_download_the_excel(auth_client, user) -> None:
    assert auth_client.get(url("export-xlsx", extracted(user))).status_code == 403


def test_the_writer_keeps_text_as_text_and_dates_as_dates() -> None:
    import datetime as dt
    from decimal import Decimal

    content = xlsx.workbook(
        [
            (
                "A/B: [x]",
                [["Text", "Money", "Date"], ["=SUM(A1)", Decimal("12.50"), dt.date(2025, 9, 23)]],
            )
        ]
    )
    package = zipfile.ZipFile(io.BytesIO(content))
    sheet = package.read("xl/worksheets/sheet1.xml").decode()
    assert "<f>" not in sheet  # never a formula
    assert "<t>=SUM(A1)</t>" in sheet
    assert "<v>12.50</v>" in sheet
    assert f"<v>{(dt.date(2025, 9, 23) - dt.date(1899, 12, 30)).days}</v>" in sheet
    assert 'name="A B   x"' in package.read("xl/workbook.xml").decode()
    for name in package.namelist():  # every part is well-formed XML
        ElementTree.fromstring(package.read(name))
    assert xlsx.column_name(0) == "A"
    assert xlsx.column_name(27) == "AB"


# ------------------------------------------------------------------ JSON


def test_json_before_approval_is_marked_pending(staff_client, user) -> None:
    doc = extracted(user)
    response = staff_client.get(url("export-json", doc))
    assert response.status_code == 200
    data = json.loads(response.content)
    assert data["schema"] == "msc-intake-export/1"
    assert data["document"]["review_status"] == "pending"
    assert data["document"]["document_type"] == "bank_statement"
    assert any(
        line["description"] == "Rent" and line["debit"] == "1500.00" for line in data["lines"]
    )
    assert {"key", "label", "value"} <= set(data["fields"][0])
    assert data["records"]
    doc.refresh_from_db()
    assert doc.status == S.NEEDS_REVIEW


def test_json_of_an_approved_document_marks_it_exported(staff_client, user) -> None:
    doc = extracted(user)
    assert staff_client.post(url("approve", doc), {}, format="json").status_code == 200
    data = json.loads(staff_client.get(url("export-json", doc)).content)
    assert data["document"]["review_status"] == "approved"
    doc.refresh_from_db()
    assert doc.status == S.EXPORTED


# ------------------------------------------------------------------ Send to portal


TOKEN = "portal-test-token"


def portal(settings, token: str = TOKEN) -> None:
    settings.DOCUMENT_INTAKE = {
        **settings.DOCUMENT_INTAKE,
        "PORTAL_EXPORT_URL": PORTAL,
        "PORTAL_EXPORT_TOKEN": token,
    }


def test_send_to_portal_posts_the_json_with_the_token(staff_client, user, settings) -> None:
    portal(settings)
    doc = extracted(user)
    with patch("httpx.post", return_value=httpx.Response(201)) as post:
        response = staff_client.post(url("send-to-portal", doc), format="json")
    assert response.status_code == 200
    assert response.json() == {"sent": True, "http_status": 201}
    sent_url = post.call_args.args[0]
    kwargs = post.call_args.kwargs
    assert sent_url == PORTAL
    assert kwargs["headers"]["Authorization"] == f"Bearer {TOKEN}"
    assert kwargs["headers"]["Idempotency-Key"] == f"{doc.pk}:1"
    assert kwargs["json"]["document"]["id"] == str(doc.pk)
    entry = AuditLog.objects.filter(document=doc, action=AuditAction.EXPORT).get()
    assert entry.metadata["format"] == "portal"
    assert TOKEN not in json.dumps(entry.metadata)


def test_a_refusing_portal_is_an_error_and_nothing_changes(staff_client, user, settings) -> None:
    portal(settings)
    doc = extracted(user)
    staff_client.post(url("approve", doc), {}, format="json")
    with patch("httpx.post", return_value=httpx.Response(500, text="stack trace")):
        response = staff_client.post(url("send-to-portal", doc), format="json")
    assert response.status_code == 502
    assert response.json()["error"]["message"] == "The portal did not accept the data (HTTP 500)."
    doc.refresh_from_db()
    assert doc.status == S.APPROVED  # not exported
    assert not AuditLog.objects.filter(document=doc, action=AuditAction.EXPORT).exists()


def test_an_unreachable_portal_is_an_error(staff_client, user, settings) -> None:
    portal(settings)
    doc = extracted(user)
    with patch("httpx.post", side_effect=httpx.ConnectError("refused")):
        response = staff_client.post(url("send-to-portal", doc), format="json")
    assert response.status_code == 502
    assert "could not be reached" in response.json()["error"]["message"]


def test_send_to_portal_needs_an_address(staff_client, user) -> None:
    response = staff_client.post(url("send-to-portal", extracted(user)), format="json")
    assert response.status_code == 409


# ------------------------------------------------------------------ review page


def test_the_review_page_offers_excel_json_and_portal(client, staff_user, user, settings) -> None:
    doc = extracted(user)
    client.force_login(staff_user)
    page = client.get(reverse("document_intake:document-review", args=[doc.pk])).content.decode()
    assert "Download Excel" in page
    assert "Download JSON" in page
    assert "Send to portal" not in page  # no address set
    portal(settings)
    page = client.get(reverse("document_intake:document-review", args=[doc.pk])).content.decode()
    assert "Send to portal (JSON)" in page
    assert "not approved yet" in page


def test_the_review_page_buttons_work(client, staff_user, user, settings) -> None:
    portal(settings)
    doc = extracted(user)
    client.force_login(staff_user)
    excel = client.get(reverse("document_intake:export-xlsx", args=[doc.pk]))
    assert excel.status_code == 200
    assert "Summary" in sheets(excel.content)
    data = client.get(reverse("document_intake:export-json", args=[doc.pk]))
    assert json.loads(data.content)["document"]["id"] == str(doc.pk)
    with patch("httpx.post", return_value=httpx.Response(200)):
        sent = client.post(reverse("document_intake:send-to-portal", args=[doc.pk]))
    assert "Sent to the portal (HTTP 200)." in sent.content.decode()
    with patch("httpx.post", return_value=httpx.Response(401)):
        refused = client.post(reverse("document_intake:send-to-portal", args=[doc.pk]))
    assert "HTTP 401" in refused.content.decode()
    assert refused["HX-Retarget"] == "#messages"


def xlsx_type() -> str:
    return "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def test_no_formula_text_in_the_file() -> None:
    content = xlsx.workbook([("S", [["H"], ["+cmd"]])])
    sheet = zipfile.ZipFile(io.BytesIO(content)).read("xl/worksheets/sheet1.xml").decode()
    assert re.search(r"<f>", sheet) is None
