"""The MSC portal's Scan link, the download, and "Send to portal" (the Excel outbox).

The portal is never called: httpx.post and httpx.stream are replaced by fakes that answer
like the portal's scan API (docs/INTEGRATION.md, section 11).
"""

from __future__ import annotations

import contextlib
import datetime as dt
import hashlib
from typing import Any
from unittest.mock import patch

import httpx
import pytest
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from document_intake.models import (
    AuditAction,
    AuditLog,
    DocType,
    Document,
    DocumentStatus,
    ExtractedLine,
    PortalDocument,
    PortalDocumentState,
    PortalSend,
    PortalSendState,
    PortalStaff,
)
from document_intake.services import export, portal
from document_intake.tests.api.test_excel_json_export import sheets
from document_intake.tests.api.test_review_api import extracted
from document_intake.tests.conftest import make_pdf
from document_intake.tests.factories import DocumentFactory, UserFactory

pytestmark = pytest.mark.django_db
S = DocumentStatus
BASE = "https://portal.example.test/scan-api/v1/"
KEY = "portal-test-key"
SCAN = "/scan"
HTMX = {"HTTP_HX_REQUEST": "true"}
FILE = make_pdf(["Sample Bank", "Statement period 2026-09-01 to 2026-09-30"])


@pytest.fixture(autouse=True)
def _portal_on(settings) -> None:
    settings.DOCUMENT_INTAKE = {
        **settings.DOCUMENT_INTAKE,
        "PORTAL_API_URL": BASE,
        "PORTAL_API_KEY": KEY,
    }


def opened(document_id: str = "doc-1", staff_id: str = "staff-1", **extra: Any) -> dict:
    answer = {
        "document_id": document_id,
        "category": "Bank Statements",
        "file_type": "pdf",
        "size": len(FILE),
        "sha256": hashlib.sha256(FILE).hexdigest(),
        "staff": {"id": staff_id, "name": "Test Staff"},
    }
    answer.update(extra)
    return answer


def answer(status: int, body: Any = None, **kwargs: Any) -> httpx.Response:
    request = httpx.Request("POST", BASE)
    if body is None:
        return httpx.Response(status, request=request, **kwargs)
    return httpx.Response(status, json=body, request=request)


def scan(client: Client, body: dict | None = None, status: int = 200, code: str = "abc123"):
    with patch("httpx.post", return_value=answer(status, body or opened())) as post:
        response = client.get(SCAN, {"code": code})
    return response, post


def serve_file(content: bytes = FILE, status: int = 200, **headers: str):
    @contextlib.contextmanager
    def stream(method: str, url: str, **kwargs: Any):
        stream.calls.append((method, url, kwargs))
        yield httpx.Response(
            status, content=content, headers=headers, request=httpx.Request(method, url)
        )

    stream.calls = []
    return stream


def downloaded(client: Client, **open_extra: Any) -> PortalDocument:
    """Scan, then the background download, done here and now."""
    scan(client, opened(**open_extra))
    link = PortalDocument.objects.get(portal_document_id=open_extra.get("document_id", "doc-1"))
    with patch("httpx.stream", serve_file()):
        assert portal.download_once(str(link.pk)) == "ready"
    link.refresh_from_db()
    return link


def portal_extracted(staff_id: str = "staff-1", document_id: str = "doc-1") -> tuple[Any, Any]:
    """(portal staff user, a bank statement with data that they opened from the portal)."""
    staff = portal.staff_user(portal._parse_open(opened(document_id, staff_id)))
    document = extracted(staff)
    link = PortalDocument.objects.create(
        portal_document_id=document_id,
        document=document,
        category="Bank Statements",
        doc_type=DocType.BANK_STATEMENT,
        file_type="pdf",
        size_bytes=1,
        sha256="0" * 64,
        first_opened_by=staff,
        state=PortalDocumentState.READY,
    )
    link.opened_by.add(staff)
    return staff, document


# ----------------------------------------------------------------- the Scan link


def test_scan_signs_the_staff_member_in_and_waits_for_the_file(client) -> None:
    response, post = scan(client)
    link = PortalDocument.objects.get()
    assert response.status_code == 302
    assert response["Location"] == reverse("document_intake:portal-document", args=[link.pk])
    assert "code" not in response["Location"]
    # The portal was asked with the code and the key.
    args, kwargs = post.call_args
    assert args[0] == BASE + "open"
    assert kwargs["json"] == {"code": "abc123"}
    assert kwargs["headers"]["Authorization"] == f"Bearer {KEY}"
    # The staff member has a user of their own, known by the portal's id, not "staff" here.
    staff = PortalStaff.objects.get(staff_id="staff-1")
    assert not staff.user.is_staff
    assert not staff.user.has_usable_password()
    assert staff.user.first_name == "Test Staff"
    assert int(client.session["_auth_user_id"]) == staff.user.pk
    assert link.state == PortalDocumentState.WAITING
    assert link.doc_type == DocType.BANK_STATEMENT
    assert list(link.opened_by.all()) == [staff.user]
    page = client.get(response["Location"])
    assert page.status_code == 200
    assert b"Getting the document from the portal" in page.content


def test_a_spent_code_says_go_back_to_the_portal(client) -> None:
    response, _ = scan(client, status=404)
    assert response.status_code == 404
    assert b"This link is no longer valid" in response.content
    assert not PortalStaff.objects.exists()


@pytest.mark.parametrize(
    ("extra", "said"),
    [
        ({"category": "Certificates"}, b"are not scanned here"),
        ({"file_type": "heic"}, b"cannot be read here yet"),
        ({"size": 26 * 1024 * 1024}, b"larger than 25 MB"),
    ],
)
def test_documents_this_system_cannot_read_are_refused(client, extra, said) -> None:
    response, _ = scan(client, opened(**extra))
    assert response.status_code == 400
    assert said in response.content
    assert not PortalDocument.objects.exists()


def test_categories_are_matched_loosely() -> None:
    found = portal._parse_open(opened(category="Supplier Invoices / Bills"))
    assert found.doc_type == DocType.INVOICE
    assert portal._parse_open(opened(category="credit card statements")).doc_type == (
        DocType.CREDIT_CARD_STATEMENT
    )


def test_portal_down_or_odd_answer(client) -> None:
    with patch("httpx.post", side_effect=httpx.ConnectError("down")):
        response = client.get(SCAN, {"code": "abc"})
    assert response.status_code == 502
    assert b"could not be reached" in response.content
    response, _ = scan(client, {"document_id": "x"})
    assert response.status_code == 502
    assert b"could not be read" in response.content


def test_a_bad_or_missing_code_never_reaches_the_portal(client) -> None:
    with patch("httpx.post") as post:
        assert client.get(SCAN).status_code == 400
        assert client.get(SCAN, {"code": "a b<script>"}).status_code == 400
    post.assert_not_called()


def test_scan_is_off_without_a_portal_address(client, settings) -> None:
    settings.DOCUMENT_INTAKE = {**settings.DOCUMENT_INTAKE, "PORTAL_API_URL": ""}
    with patch("httpx.post") as post:
        assert client.get(SCAN, {"code": "abc"}).status_code == 404
    post.assert_not_called()


def test_someone_else_signed_in_is_switched_to_the_staff_member(client, user) -> None:
    client.force_login(user)
    scan(client)
    assert int(client.session["_auth_user_id"]) == PortalStaff.objects.get().user.pk


def test_the_same_staff_member_keeps_one_user(client) -> None:
    scan(client, opened("doc-1"))
    renamed = opened("doc-2")
    renamed["staff"]["name"] = "N"
    scan(Client(), renamed)
    staff = PortalStaff.objects.get()
    assert staff.name == "N"
    assert staff.user.first_name == "N"


# ------------------------------------------------------------------- the download


def test_the_file_is_downloaded_checked_and_read_as_its_category(client) -> None:
    link = downloaded(client)
    document = link.document
    assert link.state == PortalDocumentState.READY
    assert document.doc_type == DocType.BANK_STATEMENT
    assert document.uploaded_by == link.first_opened_by
    assert document.request_reference == "doc-1"
    assert document.sha256 == hashlib.sha256(FILE).hexdigest()
    page = client.get(reverse("document_intake:portal-document", args=[link.pk]))
    assert page.status_code == 302
    assert page["Location"] == reverse("document_intake:document-review", args=[document.pk])


def test_the_download_asks_with_the_key_and_keeps_the_portals_filename(client) -> None:
    scan(client)
    link = PortalDocument.objects.get()
    stream = serve_file(**{"content-disposition": 'attachment; filename="Sept 2026.pdf"'})
    with patch("httpx.stream", stream):
        assert portal.download_once(str(link.pk)) == "ready"
    method, url, kwargs = stream.calls[0]
    assert (method, url) == ("GET", BASE + "documents/doc-1/file")
    assert kwargs["headers"]["Authorization"] == f"Bearer {KEY}"
    link.refresh_from_db()
    assert link.document.original_filename == "Sept 2026.pdf"


@pytest.mark.parametrize(
    "stream",
    [
        serve_file(content=FILE[:-10]),  # cut short
        serve_file(content=FILE[:-1] + b"X"),  # same size, other bytes
        serve_file(status=503),
        serve_file(status=429),
    ],
)
def test_a_damaged_or_busy_download_is_tried_again(client, stream) -> None:
    scan(client)
    link = PortalDocument.objects.get()
    with patch("httpx.stream", stream):
        assert portal.download_once(str(link.pk)) == "retry"
    link.refresh_from_db()
    assert link.state == PortalDocumentState.WAITING
    assert link.attempts == 1
    assert link.document is None
    portal.give_up_download(str(link.pk))
    link.refresh_from_db()
    assert link.state == PortalDocumentState.FAILED
    page = client.get(reverse("document_intake:portal-document", args=[link.pk]))
    assert b"Try again" in page.content
    client.post(reverse("document_intake:portal-document-retry", args=[link.pk]), **HTMX)
    link.refresh_from_db()
    assert link.state == PortalDocumentState.WAITING
    with patch("httpx.stream", serve_file()):
        assert portal.download_once(str(link.pk)) == "ready"


def test_a_missing_document_fails_at_once(client) -> None:
    scan(client)
    link = PortalDocument.objects.get()
    with patch("httpx.stream", serve_file(status=404)):
        assert portal.download_once(str(link.pk)) == "failed"
    link.refresh_from_db()
    assert link.error == "The portal no longer has this document."


def test_the_waiting_page_reloads_once_the_file_is_here(client) -> None:
    scan(client)
    link = PortalDocument.objects.get()
    status = reverse("document_intake:portal-document-status", args=[link.pk])
    response = client.get(status, **HTMX)
    assert response.status_code == 204
    assert "HX-Refresh" not in response
    with patch("httpx.stream", serve_file()):
        portal.download_once(str(link.pk))
    assert client.get(status, **HTMX)["HX-Refresh"] == "true"


def test_a_second_scan_continues_the_same_work(client) -> None:
    link = downloaded(client)
    with patch("httpx.stream") as stream:
        response, _ = scan(client)
    stream.assert_not_called()
    assert PortalDocument.objects.count() == 1
    assert Document.objects.count() == 1
    assert client.get(response["Location"])["Location"] == reverse(
        "document_intake:document-review", args=[link.document.pk]
    )


def test_a_deleted_document_is_fetched_again(client) -> None:
    link = downloaded(client)
    link.document.soft_delete()
    scan(client)
    link.refresh_from_db()
    assert link.document is None
    assert link.state == PortalDocumentState.WAITING


# ------------------------------------------------------------------- who sees what


def test_staff_see_only_the_documents_they_opened(client) -> None:
    link = downloaded(client)
    review = reverse("document_intake:document-review", args=[link.document.pk])
    assert client.get(review).status_code == 200
    someone_elses = DocumentFactory(uploaded_by=UserFactory())
    other_review = reverse("document_intake:document-review", args=[someone_elses.pk])
    assert client.get(other_review).status_code == 404

    second = Client()
    scan(second, opened(staff_id="staff-2"))
    assert second.get(review).status_code == 200  # they opened it too

    third = Client()
    scan(third, opened("doc-9", staff_id="staff-3"))
    assert third.get(review).status_code == 404
    waiting = reverse("document_intake:portal-document", args=[link.pk])
    assert third.get(waiting).status_code == 404


def test_portal_staff_may_review_what_they_opened(client) -> None:
    staff, document = portal_extracted()
    client.force_login(staff)
    page = client.get(reverse("document_intake:document-review", args=[document.pk]))
    assert page.status_code == 200
    assert b"Send to portal" in page.content
    assert b"Approve" in page.content


# ------------------------------------------------------------------- send the Excel


def test_send_puts_the_excel_in_the_outbox_and_the_portal_takes_it(client) -> None:
    staff, document = portal_extracted()
    client.force_login(staff)
    response = client.post(reverse("document_intake:portal-send", args=[document.pk]), **HTMX)
    assert response.status_code == 200
    assert b"Sending" in response.content
    send = PortalSend.objects.get()
    assert send.state == PortalSendState.SENDING
    found = sheets(bytes(send.content))
    assert next(iter(found)) == "Transactions"

    with patch("httpx.post", return_value=answer(201)) as post:
        assert portal.deliver_once(str(send.pk)) is None
    args, kwargs = post.call_args
    assert args[0] == BASE + "documents/doc-1/excel"
    assert kwargs["content"] == bytes(send.content)
    assert kwargs["headers"] == {
        "Authorization": f"Bearer {KEY}",
        "Content-Type": portal.XLSX_TYPE,
        "Idempotency-Key": send.idempotency_key,
        "X-Staff-Id": "staff-1",
    }
    send.refresh_from_db()
    assert send.state == PortalSendState.SENT
    assert send.http_status == 201
    assert AuditLog.objects.filter(
        document=document, action=AuditAction.EXPORT, metadata__format="portal-excel"
    ).exists()
    status = client.get(reverse("document_intake:portal-send-status", args=[document.pk]))
    assert b"Sent" in status.content


def test_200_already_had_it_is_success_too() -> None:
    staff, document = portal_extracted()
    send, _ = portal.queue_send(document, staff)
    with patch("httpx.post", return_value=answer(200)):
        portal.deliver_once(str(send.pk))
    send.refresh_from_db()
    assert send.state == PortalSendState.SENT


def test_an_approved_document_becomes_exported_once_sent() -> None:
    staff, document = portal_extracted()
    Document.objects.filter(pk=document.pk).update(status=S.APPROVED)
    document.refresh_from_db()
    send, _ = portal.queue_send(document, staff)
    with patch("httpx.post", return_value=answer(201)):
        portal.deliver_once(str(send.pk))
    document.refresh_from_db()
    assert document.status == S.EXPORTED


def test_no_answer_429_or_5xx_is_tried_again_on_the_schedule() -> None:
    staff, document = portal_extracted()
    send, _ = portal.queue_send(document, staff)
    first_key = send.idempotency_key
    waits = []
    for failure in (httpx.ConnectError("down"), answer(503), answer(429), answer(500)):
        PortalSend.objects.filter(pk=send.pk).update(next_attempt_at=timezone.now())
        kwargs = {"side_effect": failure} if isinstance(failure, Exception) else {}
        with patch("httpx.post", return_value=failure, **kwargs):
            waits.append(portal.deliver_once(str(send.pk)))
        send.refresh_from_db()
        assert send.state == PortalSendState.RETRYING
    assert waits == [60, 300, 900, 3600]
    # Not due yet: nothing is sent.
    with patch("httpx.post") as post:
        assert portal.deliver_once(str(send.pk)) is None
    post.assert_not_called()
    # Due: the same file with the same key.
    PortalSend.objects.filter(pk=send.pk).update(next_attempt_at=timezone.now())
    with patch("httpx.post", return_value=answer(201)) as post:
        portal.deliver_once(str(send.pk))
    assert post.call_args.kwargs["headers"]["Idempotency-Key"] == first_key
    send.refresh_from_db()
    assert send.state == PortalSendState.SENT
    assert send.attempts == 5


def test_401_stops_and_asks_for_the_administrator() -> None:
    staff, document = portal_extracted()
    send, _ = portal.queue_send(document, staff)
    with patch("httpx.post", return_value=answer(401)):
        assert portal.deliver_once(str(send.pk)) is None
    send.refresh_from_db()
    assert send.state == PortalSendState.FAILED
    assert "administrator" in send.error


def test_another_4xx_stops_and_shows_the_portals_error(client) -> None:
    staff, document = portal_extracted()
    send, _ = portal.queue_send(document, staff)
    with patch("httpx.post", return_value=answer(422, {"error": "Wrong document"})):
        portal.deliver_once(str(send.pk))
    send.refresh_from_db()
    assert send.state == PortalSendState.FAILED
    assert send.error == "The portal did not accept the Excel (HTTP 422). It said: Wrong document"
    client.force_login(staff)
    page = client.get(reverse("document_intake:document-review", args=[document.pk]))
    assert b"Failed" in page.content
    assert b"Wrong document" in page.content


def test_send_twice_gives_one_excel_a_correction_gives_a_new_one(client) -> None:
    staff, document = portal_extracted()
    client.force_login(staff)
    send_url = reverse("document_intake:portal-send", args=[document.pk])
    client.post(send_url, **HTMX)
    again = client.post(send_url, **HTMX)
    assert b"already on its way" in again.content
    assert PortalSend.objects.count() == 1
    first = PortalSend.objects.get()

    ExtractedLine.objects.filter(result__document=document, line_no=1).update(
        description="Corrected description"
    )
    client.post(send_url, **HTMX)
    first.refresh_from_db()
    newer = PortalSend.objects.exclude(pk=first.pk).get()
    assert first.state == PortalSendState.REPLACED  # old data never arrives after new
    assert newer.idempotency_key != first.idempotency_key

    with patch("httpx.post", return_value=answer(201)):
        portal.deliver_once(str(newer.pk))
    again = client.post(send_url, **HTMX)
    assert b"Already sent" in again.content


def test_exported_after_approved_is_not_new_data() -> None:
    """Approving changes "Review status" (pending to approved): a new Excel. Being marked
    exported after a send does not."""
    _, document = portal_extracted()
    Document.objects.filter(pk=document.pk).update(status=S.APPROVED)
    link = PortalDocument.objects.get()
    before = portal.build_excel(link)[2]
    Document.objects.filter(pk=document.pk).update(status=S.EXPORTED)
    assert portal.build_excel(link)[2] == before


def test_only_portal_staff_can_send(client, staff_user) -> None:
    _, document = portal_extracted()
    client.force_login(staff_user)
    response = client.post(reverse("document_intake:portal-send", args=[document.pk]), **HTMX)
    assert b"Only staff who opened this document from the portal" in response.content
    assert not PortalSend.objects.exists()


def test_no_send_button_for_documents_not_from_the_portal(client, staff_user) -> None:
    document = extracted(staff_user)
    client.force_login(staff_user)
    page = client.get(reverse("document_intake:document-review", args=[document.pk]))
    assert b"Send to portal</button>" not in page.content.replace(b" (JSON)", b"")


def test_a_restarted_worker_picks_up_waiting_excels() -> None:
    staff, document = portal_extracted()
    send, _ = portal.queue_send(document, staff)
    PortalSend.objects.filter(pk=send.pk).update(
        state=PortalSendState.RETRYING, next_attempt_at=timezone.now() + dt.timedelta(minutes=5)
    )
    with patch("document_intake.tasks.portal_send.apply_async") as queued:
        assert portal.resume_sends() == 1
    args, kwargs = queued.call_args
    assert args == ((str(send.pk),),)
    assert 290 < kwargs["countdown"] <= 300


def test_the_excel_of_a_split_file_holds_every_invoice() -> None:
    merged = export.merged_sheets(
        [
            ("pages 1-2", [("Line items", [["Line", "Amount"], [1, 5]]), ("Summary", [])]),
            ("page 3", [("Line items", [["Line", "Tax", "Amount"], [1, 2, 9]])]),
        ]
    )
    assert merged == [
        (
            "Line items",
            [["Invoice", "Line", "Amount", "Tax"], ["pages 1-2", 1, 5, None], ["page 3", 1, 9, 2]],
        ),
        ("Summary", [["Invoice"]]),
    ]
