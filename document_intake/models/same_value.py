"""Same-value entries and the operator's decision on them (specification, section 8).

When two or more entries have the same value the system does not decide: it records a
decision here, pending, and the operator chooses which entries to keep. Nothing is deleted:
an entry the operator does not keep is marked ``excluded_by_operator``. Decisions are kept
for audit, also when they no longer apply (``active`` False).
"""

from __future__ import annotations

from django.conf import settings
from django.db import models

from .base import TimeStampedModel
from .document import Document
from .extraction import ExtractionResult, money_field


class SameValueKind(models.TextChoices):
    WITHIN_DOCUMENT = "within_document", "Same amount inside one document"
    ACROSS_DOCUMENTS = "across_documents", "Same amount across documents"
    DOCUMENT_NUMBER = "document_number", "Same invoice / receipt number"
    SAME_FILE = "same_file", "Same file uploaded twice"


class SameValueStatus(models.TextChoices):
    PENDING = "pending", "Pending"
    REVIEW_LATER = "review_later", "Review later"
    DECIDED = "decided", "Decided"


class SameValueChoice(models.TextChoices):
    KEEP_A = "keep_a", "Keep Entry A only"
    KEEP_B = "keep_b", "Keep Entry B only"
    KEEP_BOTH = "keep_both", "Keep both"
    KEEP_SELECTED = "keep_selected", "Keep the ticked entries"


class SameValueDecision(TimeStampedModel):
    number = models.PositiveIntegerField(unique=True)
    document = models.ForeignKey(
        Document, on_delete=models.PROTECT, related_name="same_value_decisions"
    )
    result = models.ForeignKey(
        ExtractionResult, on_delete=models.PROTECT, related_name="same_value_decisions"
    )
    kind = models.CharField(max_length=32, choices=SameValueKind.choices)
    # What was found, so the same finding keeps its decision when the result is checked again.
    fingerprint = models.CharField(max_length=500)
    strong = models.BooleanField(default=False, help_text="A likely duplicate, not only a match.")
    amount = money_field()
    side = models.CharField(max_length=8, blank=True, default="")  # "out" or "in"
    # The entries compared, in order (Entry A, Entry B, ...). Each: {"key", "document_id",
    # "line_id", "line_no", "page", "date", "description", "amount", "side", "reference",
    # "source", "this_document"}. Only this document's entries may be excluded here.
    entries = models.JSONField(default=list)
    status = models.CharField(
        max_length=16, choices=SameValueStatus.choices, default=SameValueStatus.PENDING
    )
    choice = models.CharField(
        max_length=16, choices=SameValueChoice.choices, blank=True, default=""
    )
    kept = models.JSONField(default=list, blank=True)  # entry keys kept
    excluded = models.JSONField(default=list, blank=True)  # entry keys excluded
    decided_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="+",
    )
    decided_at = models.DateTimeField(null=True, blank=True)
    balance_check_after_choice = models.CharField(max_length=64, blank=True, default="")
    active = models.BooleanField(default=True)

    class Meta:
        ordering = ("number",)
        indexes = [
            models.Index(fields=["result", "active"], name="intake_samevalue_result"),
            models.Index(fields=["document", "status"], name="intake_samevalue_doc"),
        ]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(kind__in=SameValueKind.values), name="intake_samevalue_kind"
            ),
            models.CheckConstraint(
                condition=models.Q(status__in=SameValueStatus.values),
                name="intake_samevalue_status",
            ),
        ]

    def __str__(self) -> str:
        return self.decision_id

    @property
    def decision_id(self) -> str:
        """DUP-2026-000153: the year it was found and a running number."""
        return f"DUP-{self.created_at:%Y}-{self.number:06d}"

    @property
    def open(self) -> bool:
        return self.active and self.status != SameValueStatus.DECIDED
