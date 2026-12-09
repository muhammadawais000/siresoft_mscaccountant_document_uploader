"""Portal, second part: a warning when a file does not look like its category, iPhone
photos (HEIC), and deleting a document permanently."""

from __future__ import annotations

import io
from unittest.mock import patch

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client
from django.urls import reverse
from PIL import Image

from document_intake.models import (
    AuditAction,
    AuditLog,
    DocType,
    Document,
    DocumentStatus,
    ExtractedLine,
    ExtractionResult,
    PortalSend,
    ValidationIssue,
)
from document_intake.services import portal, purge, upload
from document_intake.services.extraction import run_extraction
from document_intake.tests.api.test_portal_scan import (  # noqa: F401
    _portal_on,
    opened,
    portal_extracted,
    scan,
)
from document_intake.tests.api.test_review_api import extracted
from document_intake.tests.factories import DocumentFactory
from document_intake.tests.fakes import BANK_STATEMENT, FakeProvider
from document_intake.tests.unit.test_sources import statement_pdf

pytestmark = pytest.mark.django_db
S = DocumentStatus
HTMX = {"HTTP_HX_REQUEST": "true"}


def heic(size: tuple[int, int] = (64, 48)) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", size, "white").save(buffer, format="HEIF")
    return buffer.getvalue()


# ------------------------------------------------- a file that is not its category


def checked(user, seen: str, given: str = DocType.BANK_STATEMENT, verify: bool = True):
    document = DocumentFactory(
        uploaded_by=user, content=statement_pdf(), doc_type=given, verify_doc_type=verify
    )
    provider = FakeProvider(BANK_STATEMENT, doc_type=seen)
    run_extraction(document.id, provider)
    document.refresh_from_db()
    return document, provider


def mismatch(document: Document) -> list[str]:
    return list(
        ValidationIssue.objects.filter(
            result__document=document, rule_code="doc_type_mismatch"
        ).values_list("message", flat=True)
    )


def test_a_file_that_reads_as_another_type_gets_a_warning(user) -> None:
    document, _ = checked(user, seen=DocType.INVOICE)
    assert document.status == S.NEEDS_REVIEW
    assert document.effective_doc_type == DocType.BANK_STATEMENT  # still read as its category
    assert document.detected_doc_type == DocType.INVOICE
    assert mismatch(document) == [
        "This doesn't look like a bank statement: it reads as an invoice or bill. "
        "Check the category in the portal before going on."
    ]
    issue = ValidationIssue.objects.get(result__document=document, rule_code="doc_type_mismatch")
    assert issue.severity == "warning"


def test_a_matching_file_has_no_warning(user) -> None:
    document, _ = checked(user, seen=DocType.BANK_STATEMENT)
    assert mismatch(document) == []


def test_receipt_and_invoice_count_as_the_same_kind(user) -> None:
    document, _ = checked(user, seen=DocType.RECEIPT, given=DocType.INVOICE)
    assert mismatch(document) == []


def test_files_with_a_type_chosen_here_are_not_checked(user) -> None:
    """Uploads where the uploader chose the type: no extra question, no new warning."""
    document, provider = checked(user, seen=DocType.INVOICE, verify=False)
    assert mismatch(document) == []
    assert document.detected_doc_type == ""
    assert len(provider.requests) == 1  # extraction only


def test_a_failed_check_does_not_fail_the_document(user) -> None:
    from document_intake.exceptions import MalformedModelOutput

    class CheckFails(FakeProvider):
        def complete_json(self, request):
            from document_intake.extraction import schemas

            if request.schema is schemas.CLASSIFICATION_SCHEMA:
                raise MalformedModelOutput("bad")
            return super().complete_json(request)

    document = DocumentFactory(
        uploaded_by=user,
        content=statement_pdf(),
        doc_type=DocType.BANK_STATEMENT,
        verify_doc_type=True,
    )
    run_extraction(document.id, CheckFails(BANK_STATEMENT))
    document.refresh_from_db()
    assert document.status == S.NEEDS_REVIEW
    assert mismatch(document) == []


def test_documents_from_the_portal_are_checked(client) -> None:
    from document_intake.tests.api.test_portal_scan import serve_file

    scan(client)
    link = portal.PortalDocument.objects.get()
    with patch("httpx.stream", serve_file()):
        portal.download_once(str(link.pk))
    link.refresh_from_db()
    assert link.document.verify_doc_type


# ----------------------------------------------------------------------- HEIC


def test_an_iphone_photo_is_stored_as_jpeg(user) -> None:
    document = upload.create_document(
        upload=SimpleUploadedFile("IMG_0001.HEIC", heic()), uploaded_by=user, enqueue=False
    )
    assert document.mime_type == "image/jpeg"
    assert document.original_filename == "IMG_0001.jpg"
    assert document.file.name.endswith(".jpg")
    with document.file.open("rb") as fp, Image.open(fp) as img:
        assert img.format == "JPEG"
        assert img.size == (64, 48)


def test_a_damaged_heic_is_refused(user) -> None:
    from document_intake.exceptions import UploadRejected

    bad = heic()[:200]
    with pytest.raises(UploadRejected):
        upload.create_document(
            upload=SimpleUploadedFile("broken.heic", bad), uploaded_by=user, enqueue=False
        )


def test_the_upload_page_offers_heic(client, user) -> None:
    client.force_login(user)
    page = client.get(reverse("document_intake:document-list"))
    assert b".heic" in page.content


def test_the_portal_may_send_heic(client) -> None:
    response, _ = scan(client, opened(file_type="heic"))
    assert response.status_code == 302


# ----------------------------------------------------------- delete permanently


def test_delete_permanently_removes_the_file_and_the_data(staff_user) -> None:
    document = extracted(staff_user)
    name = document.file.name
    storage = document.file.storage
    assert storage.exists(name)
    with patch("django.db.transaction.on_commit", lambda fn: fn()):
        assert purge.purge_document(document, staff_user) == 1
    assert not storage.exists(name)
    assert not ExtractionResult.objects.filter(document=document).exists()
    assert not ExtractedLine.all_objects.filter(result__document=document).exists()
    row = Document.all_objects.get(pk=document.pk)
    assert row.purged_at is not None
    assert row.is_deleted
    assert row.original_filename == "Deleted document"
    assert row.file.name == ""
    assert not Document.objects.filter(pk=document.pk).exists()
    # The audit trail is untouched, and says who deleted it.
    entries = AuditLog.objects.filter(document=document)
    assert entries.filter(action=AuditAction.EXTRACT).exists()
    assert entries.filter(action=AuditAction.DELETE, metadata__permanent=True).exists()


def test_approved_documents_cannot_be_deleted_permanently(staff_user) -> None:
    from document_intake.exceptions import InvalidTransition

    document = extracted(staff_user)
    Document.objects.filter(pk=document.pk).update(status=S.APPROVED)
    with pytest.raises(InvalidTransition):
        purge.purge_document(document, staff_user)
    assert ExtractionResult.objects.filter(document=document).exists()


def test_a_split_file_goes_with_its_parts(staff_user) -> None:
    parent = DocumentFactory(uploaded_by=staff_user, status=S.SPLIT, doc_type=DocType.INVOICE)
    parts = [
        DocumentFactory(
            uploaded_by=staff_user, split_from=parent, source_first_page=n, status=S.NEEDS_REVIEW
        )
        for n in (1, 2)
    ]
    assert purge.purge_document(parent, staff_user) == 3
    for doc in [parent, *parts]:
        assert Document.all_objects.get(pk=doc.pk).purged_at is not None


def test_the_portal_excels_are_removed_and_a_new_scan_fetches_again(client) -> None:
    staff, document = portal_extracted()
    portal.queue_send(document, staff)
    assert PortalSend.objects.exists()
    purge.purge_document(document, staff)
    assert not PortalSend.objects.exists()
    scan(client)  # same portal document id: fetched again, new work
    link = portal.PortalDocument.objects.get()
    assert link.document is None
    assert link.state == "waiting"


def test_reviewers_delete_permanently_from_the_review_page(client) -> None:
    staff, document = portal_extracted()
    client.force_login(staff)
    review = reverse("document_intake:document-review", args=[document.pk])
    assert b"Delete permanently" in client.get(review).content
    response = client.post(reverse("document_intake:purge-document", args=[document.pk]), **HTMX)
    assert response.status_code == 204
    assert response["HX-Redirect"] == reverse("document_intake:document-list")
    assert Document.all_objects.get(pk=document.pk).purged_at is not None


def test_a_client_who_may_only_look_cannot_delete_permanently(user, staff_user) -> None:
    document = extracted(user)
    client = Client()
    client.force_login(user)
    review = reverse("document_intake:document-review", args=[document.pk])
    assert b"Delete permanently" not in client.get(review).content
    response = client.post(reverse("document_intake:purge-document", args=[document.pk]), **HTMX)
    assert response.status_code == 403
    assert Document.objects.filter(pk=document.pk).exists()


def test_the_api_deletes_permanently(staff_client, user) -> None:
    document = extracted(user)
    response = staff_client.post(
        reverse("document_intake_api:document-delete-permanently", kwargs={"pk": document.pk})
    )
    assert response.status_code == 200
    assert response.json() == {"deleted": 1}
