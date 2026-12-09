"""The MSC portal's scan API: open a document from a Scan code, send its Excel back.

The flow (docs/INTEGRATION.md, section 11):

1. Staff click Scan in the portal; their browser opens ``/scan?code=...`` here.
2. :func:`open_code` asks the portal what the code is for (``POST open``): the portal's
   document id, its category, size and SHA-256, and the staff member. A code works once.
3. :func:`staff_user` signs that staff member in (a user of their own, never "staff" here,
   who sees only the documents they opened from the portal).
4. :func:`link_document` remembers the portal document; :func:`download_once` fetches the
   file in the background (``GET documents/<id>/file``), checks size and SHA-256, and
   uploads it like any other file. The same portal document opens the same work again.
5. "Send to portal": :func:`queue_send` builds the Excel and keeps it in an outbox;
   :func:`deliver_once` POSTs it (``documents/<id>/excel``) until the portal confirms.

The API key is sent only in the Authorization header, and neither the key, the code nor
anything the portal answers is written to the logs.
"""

from __future__ import annotations

import datetime as dt
import email.message
import hashlib
import json
import logging
import re
import uuid
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any, Literal
from urllib.parse import quote

import httpx
from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import transaction
from django.utils import timezone

from document_intake.conf import intake_settings
from document_intake.exceptions import (
    IntakeError,
    InvalidTransition,
    PortalLinkInvalid,
    PortalUnavailable,
    UploadRejected,
)
from document_intake.models import (
    AuditAction,
    DocType,
    Document,
    DocumentStatus,
    PortalDocument,
    PortalDocumentState,
    PortalSend,
    PortalSendState,
    PortalStaff,
)

from . import audit, export, lifecycle, upload, xlsx

logger = logging.getLogger(__name__)

XLSX_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

# The portal's four categories, and the document type each one is read as.
CATEGORY_TYPES = {
    "bank statements": DocType.BANK_STATEMENT,
    "credit card statements": DocType.CREDIT_CARD_STATEMENT,
    "supplier invoices/bills": DocType.INVOICE,
    "receipts": DocType.RECEIPT,
}
# The portal's file types, and the extension the file is stored with.
FILE_TYPES = {
    "pdf": ".pdf",
    "jpg": ".jpg",
    "jpeg": ".jpg",
    "png": ".png",
    "heic": ".heic",  # iPhone photos: turned into JPEG on arrival
    "heif": ".heif",
}

_CODE = re.compile(r"^[A-Za-z0-9._~-]{1,256}$")
_PORTAL_ID = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_IN_PROGRESS = {DocumentStatus.UPLOADED, DocumentStatus.PROCESSING}
_PENDING = (PortalSendState.SENDING, PortalSendState.RETRYING)
# A task that arrives this much early still counts as due (clocks, broker delays).
_DUE_SLACK = dt.timedelta(seconds=5)


def enabled() -> bool:
    return bool(str(intake_settings.PORTAL_API_URL or "").strip())


def valid_code(code: str) -> bool:
    return bool(_CODE.match(code))


def _url(path: str) -> str:
    base = str(intake_settings.PORTAL_API_URL or "").strip()
    if not base:
        raise InvalidTransition("The portal is not set up here (INTAKE_PORTAL_API_URL).")
    return base.rstrip("/") + "/" + path


def _headers(**extra: str) -> dict[str, str]:
    headers = dict(extra)
    key = str(intake_settings.PORTAL_API_KEY or "").strip()
    if key:
        headers["Authorization"] = f"Bearer {key}"
    return headers


def _timeout() -> float:
    return float(intake_settings.PORTAL_API_TIMEOUT_SECONDS)


def _document_path(portal_document_id: str, rest: str) -> str:
    return f"documents/{quote(portal_document_id, safe='')}/{rest}"


# ------------------------------------------------------------------------ open a code


@dataclass(frozen=True)
class Opened:
    """What the portal says a Scan code is for."""

    document_id: str
    category: str
    doc_type: str
    file_type: str
    size: int
    sha256: str
    staff_id: str
    staff_name: str


def _text(data: dict[str, Any], key: str, limit: int) -> str:
    value = data.get(key)
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise ValueError(key)
    return value.strip()


def _parse_open(data: Any) -> Opened:
    if not isinstance(data, dict):
        raise ValueError("answer")
    staff = data.get("staff")
    if not isinstance(staff, dict):
        raise ValueError("staff")
    document_id = _text(data, "document_id", 128)
    if not _PORTAL_ID.match(document_id):
        raise ValueError("document_id")
    size = data.get("size")
    if not isinstance(size, int) or isinstance(size, bool) or size <= 0:
        raise ValueError("size")
    sha256 = _text(data, "sha256", 64).lower()
    if not _SHA256.match(sha256):
        raise ValueError("sha256")
    name = staff.get("name")
    category = _text(data, "category", 64)
    return Opened(
        document_id=document_id,
        category=category,
        doc_type=CATEGORY_TYPES.get(_category_key(category), ""),
        file_type=_text(data, "file_type", 16).lower().lstrip("."),
        size=size,
        sha256=sha256,
        staff_id=_text(staff, "id", 128),
        staff_name=name.strip()[:255] if isinstance(name, str) else "",
    )


def _category_key(category: str) -> str:
    return re.sub(r"\s*/\s*", "/", " ".join(category.lower().split()))


def open_code(code: str) -> Opened:
    """Ask the portal what ``code`` is for. The code is spent: it works once.

    Raises:
        PortalLinkInvalid: the portal does not know the code (used, expired or wrong).
        PortalUnavailable: the portal could not be reached or gave an unusable answer.
    """
    try:
        response = httpx.post(
            _url("open"), json={"code": code}, headers=_headers(), timeout=_timeout()
        )
    except httpx.HTTPError as exc:
        raise PortalUnavailable(
            "The portal could not be reached. Please try again in a moment."
        ) from exc
    if response.status_code in (404, 410):
        raise PortalLinkInvalid(
            "This link is no longer valid. Go back to the portal and click Scan again."
        )
    if response.status_code == 401:
        logger.error("portal refused the API key", extra={"http_status": 401})
        raise PortalUnavailable(
            "The portal did not accept this system's key. Please tell the administrator."
        )
    if not 200 <= response.status_code < 300:
        raise PortalUnavailable(
            f"The portal answered with an error (HTTP {response.status_code}). "
            "Go back to the portal and click Scan again."
        )
    try:
        return _parse_open(response.json())
    except ValueError as exc:  # also json.JSONDecodeError
        logger.warning("portal open answer not usable", extra={"problem": str(exc)[:40]})
        raise PortalUnavailable(
            "The portal's answer could not be read. Please tell the administrator."
        ) from exc


def check_readable(opened: Opened) -> None:
    """Refuse, before anything is stored, a document this system cannot read.

    Raises:
        UploadRejected: with a message for the staff member.
    """
    if not opened.doc_type:
        raise UploadRejected(
            f"Documents of the category “{opened.category}” are not scanned here. Only "
            "Bank Statements, Credit Card Statements, Supplier Invoices/Bills and Receipts."
        )
    if opened.file_type not in FILE_TYPES:
        raise UploadRejected(
            f"This file type ({opened.file_type}) cannot be read here. PDF, JPG, PNG and HEIC can."
        )
    max_bytes: int = intake_settings.MAX_UPLOAD_BYTES
    if opened.size > max_bytes:
        raise UploadRejected(f"The file is larger than {max_bytes // (1024 * 1024)} MB.")


# ------------------------------------------------------------------- the staff member


def staff_user(opened: Opened) -> Any:
    """The user of this portal staff member: made the first time, their name kept current.

    Known by the portal's staff id only. The user has no password and is not "staff" here:
    they see only the documents they opened from the portal.
    """
    user_model = get_user_model()
    with transaction.atomic():
        staff = (
            PortalStaff.objects.select_for_update()
            .select_related("user")
            .filter(staff_id=opened.staff_id)
            .first()
        )
        if staff is None:
            user = user_model(username=f"portal-{uuid.uuid4().hex[:20]}")
            user.set_unusable_password()
            user.first_name = opened.staff_name[:150]
            user.save()
            return PortalStaff.objects.create(
                user=user, staff_id=opened.staff_id, name=opened.staff_name
            ).user
        user = staff.user
        if staff.name != opened.staff_name and opened.staff_name:
            staff.name = opened.staff_name
            staff.save(update_fields=["name", "updated_at"])
            user.first_name = opened.staff_name[:150]
            user.save(update_fields=["first_name"])
        return user


def staff_id_of(user: Any) -> str:
    """The portal's id of this user, or "" for a user who is not portal staff."""
    if not getattr(user, "is_authenticated", False):
        return ""
    staff = PortalStaff.objects.filter(user_id=user.pk).first()
    return staff.staff_id if staff else ""


def is_portal_staff(user: Any) -> bool:
    return bool(
        getattr(user, "is_authenticated", False)
        and PortalStaff.objects.filter(user_id=user.pk).exists()
    )


# --------------------------------------------------------------------- the document


def link_document(opened: Opened, user: Any) -> PortalDocument:
    """The portal document for ``opened``, opened by ``user``; its download queued if needed.

    The same portal document always gives the same record, so a second Scan continues the
    work. If the document here was deleted, or the last download failed, it is fetched again.
    """
    with transaction.atomic():
        link = (
            PortalDocument.objects.select_for_update()
            .filter(portal_document_id=opened.document_id)
            .first()
        )
        if link is None:
            link = PortalDocument(portal_document_id=opened.document_id, first_opened_by=user)
        if link.document_id is not None:
            current = Document.all_objects.filter(pk=link.document_id).first()
            if current is None or current.is_deleted:
                link.document = None
                link.state = PortalDocumentState.WAITING
        if link.document_id is None:
            link.category = opened.category
            link.doc_type = opened.doc_type
            link.file_type = opened.file_type
            link.size_bytes = opened.size
            link.sha256 = opened.sha256
            if link.state == PortalDocumentState.FAILED:
                link.state = PortalDocumentState.WAITING
            if link.state == PortalDocumentState.WAITING:
                link.attempts = 0
                link.error = ""
        link.save()
        link.opened_by.add(user)
        if link.document_id is None:
            link_id = link.pk
            transaction.on_commit(lambda: _enqueue_download(link_id))
    return link


def retry_download(link: PortalDocument) -> None:
    """Try a failed download again (the staff member clicked "Try again")."""
    with transaction.atomic():
        locked = PortalDocument.objects.select_for_update().get(pk=link.pk)
        if locked.document_id is not None or locked.state != PortalDocumentState.FAILED:
            return
        locked.state = PortalDocumentState.WAITING
        locked.attempts = 0
        locked.error = ""
        locked.save(update_fields=["state", "attempts", "error", "updated_at"])
        transaction.on_commit(lambda: _enqueue_download(locked.pk))


def links_for(user: Any) -> Any:
    """Portal documents this user opened."""
    return PortalDocument.objects.filter(opened_by=user)


def landing(link: PortalDocument) -> Document | None:
    """The document to open for ``link``, once it is here (not deleted)."""
    if link.document_id is None:
        return None
    return Document.objects.filter(pk=link.document_id).first()


def _enqueue_download(link_id: uuid.UUID) -> None:
    from document_intake.tasks import portal_download

    portal_download.delay(str(link_id))


Outcome = Literal["ready", "retry", "failed", "skip"]


class _TryAgain(Exception):
    """A download or send that may work later (no answer, 429, 5xx, a damaged file)."""


class _GiveUp(Exception):
    """A download or send that will not work by trying again."""


def _filename(response: httpx.Response, link: PortalDocument) -> str:
    extension = FILE_TYPES[link.file_type]
    header = response.headers.get("content-disposition", "")
    name = ""
    if header:
        message = email.message.Message()
        message["content-disposition"] = header
        name = upload.sanitize_filename(message.get_filename() or "")
    if not name or name == "document":
        name = f"{link.category} {link.portal_document_id[:8]}"
    if PurePosixPath(name).suffix.lower() != extension:
        name = f"{PurePosixPath(name).stem or name}{extension}"
    return name


def _fetch(link: PortalDocument) -> SimpleUploadedFile:
    max_bytes: int = intake_settings.MAX_UPLOAD_BYTES
    try:
        with httpx.stream(
            "GET",
            _url(_document_path(link.portal_document_id, "file")),
            headers=_headers(),
            timeout=_timeout(),
        ) as response:
            status = response.status_code
            if status == 429 or status >= 500:
                raise _TryAgain(f"The portal was busy (HTTP {status}); trying again.")
            if status == 401:
                logger.error("portal refused the API key", extra={"http_status": 401})
                raise _GiveUp(
                    "The portal did not accept this system's key. Please tell the administrator."
                )
            if status == 404:
                raise _GiveUp("The portal no longer has this document.")
            if not 200 <= status < 300:
                raise _GiveUp(f"The portal did not give the document (HTTP {status}).")
            body = bytearray()
            for chunk in response.iter_bytes():
                body.extend(chunk)
                if len(body) > max_bytes:
                    raise _GiveUp(f"The file is larger than {max_bytes // (1024 * 1024)} MB.")
            name = _filename(response, link)
    except httpx.HTTPError as exc:
        raise _TryAgain("The portal could not be reached; trying again.") from exc
    data = bytes(body)
    if len(data) != link.size_bytes or hashlib.sha256(data).hexdigest() != link.sha256:
        raise _TryAgain("The file did not arrive whole; trying again.")
    return SimpleUploadedFile(name, data)


def download_once(link_id: str) -> Outcome:
    """One try at fetching the portal document and uploading it here.

    "skip": nothing to do (already here, failed, or another worker has it).
    """
    with transaction.atomic():
        link = (
            PortalDocument.objects.select_for_update(skip_locked=True)
            .filter(pk=link_id, state=PortalDocumentState.WAITING, document__isnull=True)
            .select_related("first_opened_by")
            .first()
        )
        if link is None:
            return "skip"
        link.attempts += 1
        try:
            file = _fetch(link)
            document = upload.create_document(
                upload=file,
                uploaded_by=link.first_opened_by,
                doc_type=link.doc_type,
                request_reference=link.portal_document_id,
                verify_doc_type=True,
            )
        except _TryAgain as exc:
            link.error = str(exc)
            link.save(update_fields=["attempts", "error", "updated_at"])
            return "retry"
        except (_GiveUp, UploadRejected) as exc:
            _fail(link, str(exc))
            return "failed"
        link.document = document
        link.state = PortalDocumentState.READY
        link.error = ""
        link.save(update_fields=["document", "state", "attempts", "error", "updated_at"])
    logger.info(
        "portal document downloaded",
        extra={"portal_link": str(link.pk), "document_id": str(document.pk)},
    )
    return "ready"


def _fail(link: PortalDocument, message: str) -> None:
    link.state = PortalDocumentState.FAILED
    link.error = message[:500]
    link.save(update_fields=["state", "attempts", "error", "updated_at"])
    logger.warning("portal download failed", extra={"portal_link": str(link.pk)})


def give_up_download(link_id: str, message: str = "") -> None:
    """The last try failed: show the download as failed, with "Try again"."""
    with transaction.atomic():
        link = (
            PortalDocument.objects.select_for_update()
            .filter(pk=link_id, state=PortalDocumentState.WAITING, document__isnull=True)
            .first()
        )
        if link is not None:
            _fail(link, message or link.error or "The document could not be fetched.")


# ------------------------------------------------------------------ send the Excel


def link_for(document: Document) -> PortalDocument | None:
    """The portal document ``document`` came from (itself, or the file it was split from)."""
    ids = [document.pk] + ([document.split_from_id] if document.split_from_id else [])
    return PortalDocument.objects.filter(document_id__in=ids).order_by("created_at").first()


def _documents_of(link: PortalDocument) -> tuple[Document, list[Document]]:
    """(the file, the documents its Excel holds: the file itself, or its parts)."""
    root = landing(link)
    if root is None:
        raise InvalidTransition("The document of this portal link was deleted.")
    if root.status == DocumentStatus.SPLIT:
        parts = list(Document.objects.filter(split_from=root).order_by("source_first_page"))
        if not parts:
            raise InvalidTransition("The invoices of this file are not ready yet.")
        return root, parts
    return root, [root]


def _sheets(document: Document) -> list[tuple[str, list[Any]]]:
    if document.status in _IN_PROGRESS:
        raise InvalidTransition(
            f"“{document.original_filename}” is still being read; send when it is done."
        )
    result = document.latest_result()
    if result is None:
        raise InvalidTransition(
            f"“{document.original_filename}” has no data to send. Reprocess or delete it first."
        )
    return export.workbook_sheets(document, result)


def build_excel(link: PortalDocument) -> tuple[str, bytes, str]:
    """(filename, .xlsx bytes, fingerprint of the data) of everything in ``link``'s file.

    A file split into invoices gives one workbook: each sheet holds every invoice, with an
    "Invoice" column naming its pages. The fingerprint changes when the data changes, not
    when only the status does (approved, exported).
    """
    root, documents = _documents_of(link)
    if documents == [root]:
        sheets = _sheets(root)
    else:
        sheets = export.merged_sheets(
            [(part.source_pages or part.original_filename, _sheets(part)) for part in documents]
        )
    data = [
        (name, [row for row in rows if not (name == "Summary" and _is_status_row(row))])
        for name, rows in sheets
    ]
    fingerprint = hashlib.sha256(
        json.dumps(data, default=str, ensure_ascii=False).encode()
    ).hexdigest()
    stem = PurePosixPath(root.original_filename).stem or "document"
    return f"{stem}.xlsx", xlsx.workbook(sheets), fingerprint


def _is_status_row(row: list[Any]) -> bool:
    return len(row) >= 2 and row[-2] == "Status"


def queue_send(document: Document, user: Any) -> tuple[PortalSend, bool]:
    """Keep the Excel of ``document``'s file in the outbox and start sending it.

    (send, True) for a new Excel. (send, False) when the same data is already on its way or
    was sent: nothing new is queued. A newer Excel replaces an older one not sent yet, so
    the portal never gets old data after new.

    Raises:
        InvalidTransition: not opened from the portal, not ready, or not portal staff.
    """
    if not enabled():
        raise InvalidTransition("The portal is not set up here (INTAKE_PORTAL_API_URL).")
    link = link_for(document)
    if link is None:
        raise InvalidTransition("This document was not opened from the portal.")
    staff_id = staff_id_of(user)
    if not staff_id:
        raise InvalidTransition(
            "Only staff who opened this document from the portal (Scan) can send it."
        )
    filename, content, fingerprint = build_excel(link)
    key = hashlib.sha256(f"{link.portal_document_id}\n{fingerprint}".encode()).hexdigest()
    with transaction.atomic():
        PortalDocument.objects.select_for_update().filter(pk=link.pk).first()
        same = (
            link.sends.filter(idempotency_key=key, state__in=[*_PENDING, PortalSendState.SENT])
            .order_by("-created_at")
            .first()
        )
        if same is not None:
            return same, False
        link.sends.filter(state__in=_PENDING).update(
            state=PortalSendState.REPLACED, next_attempt_at=None, updated_at=timezone.now()
        )
        send = PortalSend.objects.create(
            portal_document=link,
            document=document,
            filename=filename[:255],
            content=content,
            idempotency_key=key,
            staff_id=staff_id,
            sent_by=user,
            state=PortalSendState.SENDING,
            next_attempt_at=timezone.now(),
        )
        transaction.on_commit(lambda: _enqueue_send(send.pk))
    return send, True


def latest_send(document: Document) -> PortalSend | None:
    """The newest Excel of ``document``'s file that still counts (not replaced)."""
    link = link_for(document)
    if link is None:
        return None
    return link.sends.exclude(state=PortalSendState.REPLACED).order_by("-created_at").first()


def _enqueue_send(send_id: uuid.UUID, countdown: float = 0) -> None:
    from document_intake.tasks import portal_send

    portal_send.apply_async((str(send_id),), countdown=max(0.0, countdown))


def _retry_delay(attempts: int) -> int:
    delays = tuple(intake_settings.PORTAL_SEND_RETRY_SECONDS)
    if attempts - 1 < len(delays):
        return int(delays[attempts - 1])
    return int(intake_settings.PORTAL_SEND_RETRY_EVERY_SECONDS)


def _portal_message(response: httpx.Response) -> str:
    """A short error text from the portal's JSON answer, to show the staff member."""
    try:
        data = response.json()
    except ValueError:
        return ""
    if isinstance(data, dict):
        for key in ("error", "message", "detail"):
            value = data.get(key)
            if isinstance(value, str) and value.strip():
                return " ".join(value.split())[:200]
    return ""


def deliver_once(send_id: str) -> float | None:
    """One try at sending an Excel from the outbox. Seconds until the next try, or None.

    None when it was taken (200, 201), refused for good (401, other 4xx), is not due yet,
    or another worker has it.
    """
    with transaction.atomic():
        send = (
            PortalSend.objects.select_for_update(skip_locked=True)
            .filter(pk=send_id, state__in=_PENDING)
            .select_related("portal_document", "sent_by")
            .first()
        )
        if send is None:
            return None
        now = timezone.now()
        if send.next_attempt_at and send.next_attempt_at > now + _DUE_SLACK:
            return None
        send.attempts += 1
        link = send.portal_document
        try:
            response = httpx.post(
                _url(_document_path(link.portal_document_id, "excel")),
                content=bytes(send.content),
                headers=_headers(
                    **{
                        "Content-Type": XLSX_TYPE,
                        "Idempotency-Key": send.idempotency_key,
                        "X-Staff-Id": send.staff_id,
                    }
                ),
                timeout=_timeout(),
            )
        except httpx.HTTPError:
            return _later(send, None, "The portal could not be reached; trying again.")
        status = response.status_code
        if 200 <= status < 300:
            _sent(send, status)
            return None
        if status == 429 or status >= 500:
            return _later(send, status, f"The portal was busy (HTTP {status}); trying again.")
        if status == 401:
            logger.error("portal refused the API key", extra={"http_status": 401})
            message = (
                "The portal did not accept this system's key (HTTP 401). "
                "Please tell the administrator."
            )
        else:
            detail = _portal_message(response)
            message = f"The portal did not accept the Excel (HTTP {status})." + (
                f" It said: {detail}" if detail else ""
            )
        send.state = PortalSendState.FAILED
        send.http_status = status
        send.error = message[:500]
        send.next_attempt_at = None
        send.save()
        logger.warning(
            "portal send refused", extra={"portal_send": str(send.pk), "http_status": status}
        )
        return None


def _later(send: PortalSend, status: int | None, message: str) -> float:
    delay = _retry_delay(send.attempts)
    send.state = PortalSendState.RETRYING
    send.http_status = status
    send.error = message
    send.next_attempt_at = timezone.now() + dt.timedelta(seconds=delay)
    send.save()
    logger.info(
        "portal send will retry",
        extra={"portal_send": str(send.pk), "http_status": status, "in_seconds": delay},
    )
    return float(delay)


def _sent(send: PortalSend, status: int) -> None:
    send.state = PortalSendState.SENT
    send.http_status = status
    send.error = ""
    send.sent_at = timezone.now()
    send.next_attempt_at = None
    send.save()
    try:
        _, documents = _documents_of(send.portal_document)
    except IntakeError:
        documents = []
    for document in documents:
        if document.status == DocumentStatus.APPROVED:
            lifecycle.mark_exported(document, send.sent_by)
        audit.record(
            AuditAction.EXPORT,
            document,
            send.sent_by,
            format="portal-excel",
            http_status=status,
            portal_send=str(send.pk),
        )
    logger.info("portal send taken", extra={"portal_send": str(send.pk), "http_status": status})


def resume_sends() -> int:
    """Queue every Excel still waiting for the portal (after a worker restart)."""
    now = timezone.now()
    count = 0
    for send_id, next_at in PortalSend.objects.filter(state__in=_PENDING).values_list(
        "pk", "next_attempt_at"
    ):
        wait = (next_at - now).total_seconds() if next_at else 0
        _enqueue_send(send_id, wait)
        count += 1
    return count
