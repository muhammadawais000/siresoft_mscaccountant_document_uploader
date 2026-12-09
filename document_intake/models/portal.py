"""The MSC portal's side of a document: who opened it, where it came from, what was sent.

Staff click Scan in the portal; ``/scan?code=...`` asks the portal which document and which
staff member the code is for (docs/INTEGRATION.md, section 11). The staff member gets a user
here (``PortalStaff``), the portal's document is downloaded once (``PortalDocument``), and
each Excel sent back waits in an outbox (``PortalSend``) until the portal confirms it.
"""

from __future__ import annotations

from django.conf import settings
from django.db import models

from .base import TimeStampedModel
from .document import Document


class PortalStaff(TimeStampedModel):
    """A portal staff member, known by the portal's own id (never by name)."""

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="intake_portal_staff"
    )
    staff_id = models.CharField(max_length=128, unique=True)
    name = models.CharField(max_length=255, blank=True, default="")

    def __str__(self) -> str:
        return self.name or self.staff_id


class PortalDocumentState(models.TextChoices):
    WAITING = "waiting", "Getting the document"
    READY = "ready", "Ready"
    FAILED = "failed", "Download failed"


class PortalDocument(TimeStampedModel):
    """One document of the portal, and the document it became here.

    The portal gives the same ``portal_document_id`` for the same file, so a second Scan
    opens the existing work instead of starting again.
    """

    portal_document_id = models.CharField(max_length=128, unique=True)
    document = models.ForeignKey(
        Document,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="portal_links",
    )
    category = models.CharField(max_length=64)
    doc_type = models.CharField(max_length=32)
    file_type = models.CharField(max_length=16)
    size_bytes = models.PositiveBigIntegerField()
    sha256 = models.CharField(max_length=64)
    # Everyone who opened it from the portal: they (and only they) see it, with its parts.
    opened_by = models.ManyToManyField(
        settings.AUTH_USER_MODEL, related_name="intake_portal_documents", blank=True
    )
    first_opened_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+"
    )
    state = models.CharField(
        max_length=16, choices=PortalDocumentState.choices, default=PortalDocumentState.WAITING
    )
    attempts = models.PositiveIntegerField(default=0)
    error = models.CharField(max_length=500, blank=True, default="")

    def __str__(self) -> str:
        return f"portal document {self.portal_document_id} ({self.state})"


class PortalSendState(models.TextChoices):
    SENDING = "sending", "Sending"
    SENT = "sent", "Sent"
    RETRYING = "retrying", "Trying again"
    FAILED = "failed", "Failed"
    # A newer Excel of the same document was queued before this one reached the portal.
    REPLACED = "replaced", "Replaced by a newer Excel"


class PortalSend(TimeStampedModel):
    """One Excel for the portal, kept until the portal confirms it (the outbox).

    Every try sends the same bytes with the same ``idempotency_key``; corrected data makes
    a new Excel with a new key.
    """

    portal_document = models.ForeignKey(
        PortalDocument, on_delete=models.PROTECT, related_name="sends"
    )
    document = models.ForeignKey(Document, on_delete=models.PROTECT, related_name="+")
    filename = models.CharField(max_length=255)
    content = models.BinaryField()
    idempotency_key = models.CharField(max_length=64)
    staff_id = models.CharField(max_length=128)
    sent_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+"
    )
    state = models.CharField(
        max_length=16, choices=PortalSendState.choices, default=PortalSendState.SENDING
    )
    attempts = models.PositiveIntegerField(default=0)
    next_attempt_at = models.DateTimeField(null=True, blank=True)
    http_status = models.PositiveIntegerField(null=True, blank=True)
    error = models.CharField(max_length=500, blank=True, default="")
    sent_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        indexes = [
            models.Index(fields=["state", "next_attempt_at"], name="intake_portal_send_due"),
        ]

    def __str__(self) -> str:
        return f"Excel for {self.portal_document.portal_document_id} ({self.state})"
