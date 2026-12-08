"""API serializers: explicit fields, input shape only. No business logic here."""

from __future__ import annotations

from typing import Any

from rest_framework import serializers

from document_intake.models import (
    AuditLog,
    DocType,
    Document,
    DocumentStatus,
    ExtractedField,
    ExtractedLine,
    ExtractionResult,
    SameValueDecision,
    ValidationIssue,
)
from document_intake.services import card_statement, same_value

# ------------------------------------------------------------------ documents


class DocumentUploadSerializer(serializers.Serializer[None]):
    """Multipart upload input. File checks happen in ``services.upload``."""

    file = serializers.FileField(allow_empty_file=True, use_url=False)
    doc_type = serializers.ChoiceField(choices=DocType.choices, default=DocType.AUTO)
    owner_reference = serializers.UUIDField(required=False, allow_null=True, default=None)
    request_reference = serializers.CharField(
        required=False, allow_blank=True, max_length=128, default=""
    )
    # The client company's own name: tells a supplier bill from a sales invoice.
    company_name = serializers.CharField(
        required=False, allow_blank=True, max_length=255, default=""
    )


class DocumentSerializer(serializers.ModelSerializer[Document]):
    uploaded_by: serializers.PrimaryKeyRelatedField[Any] = serializers.PrimaryKeyRelatedField(
        read_only=True
    )
    duplicate_of: serializers.PrimaryKeyRelatedField[Any] = serializers.PrimaryKeyRelatedField(
        read_only=True
    )
    effective_doc_type = serializers.CharField(read_only=True)
    split_from: serializers.PrimaryKeyRelatedField[Any] = serializers.PrimaryKeyRelatedField(
        read_only=True
    )
    open_issues = serializers.SerializerMethodField()
    open_errors = serializers.SerializerMethodField()

    class Meta:
        model = Document
        fields = (
            "id",
            "original_filename",
            "mime_type",
            "size_bytes",
            "sha256",
            "doc_type",
            "detected_doc_type",
            "effective_doc_type",
            "status",
            "extraction_method",
            "page_count",
            "error_message",
            "duplicate_of",
            "owner_reference",
            "request_reference",
            "uploaded_by",
            "open_issues",
            "open_errors",
            "created_at",
            "updated_at",
            "company_name",
            "split_from",
            "source_first_page",
            "source_last_page",
            "source_page_numbers",
        )
        read_only_fields = fields

    def get_open_issues(self, obj: Document) -> int:
        return int(getattr(obj, "open_issues", 0) or 0)

    def get_open_errors(self, obj: Document) -> int:
        return int(getattr(obj, "open_errors", 0) or 0)


class DocumentFilterSerializer(serializers.Serializer[None]):
    """Query-string filters for the document list."""

    status = serializers.MultipleChoiceField(choices=DocumentStatus.choices, required=False)
    doc_type = serializers.ChoiceField(choices=DocType.choices, required=False)
    owner_reference = serializers.UUIDField(required=False)
    created_from = serializers.DateField(required=False)
    created_to = serializers.DateField(required=False)
    search = serializers.CharField(required=False, max_length=100)
    ordering = serializers.ChoiceField(
        choices=["created_at", "-created_at", "original_filename", "-original_filename"],
        required=False,
        default="-created_at",
    )


# --------------------------------------------------------------------- result


class ExtractedFieldSerializer(serializers.ModelSerializer[ExtractedField]):
    class Meta:
        model = ExtractedField
        fields = (
            "id",
            "key",
            "label",
            "position",
            "value",
            "normalized_value",
            "status",
            "status_reason",
            "edited_by",
            "edited_at",
        )
        read_only_fields = fields


class ExtractedLineSerializer(serializers.ModelSerializer[ExtractedLine]):
    class Meta:
        model = ExtractedLine
        fields = (
            "id",
            "line_no",
            "date",
            "description",
            "debit",
            "credit",
            "amount",
            "balance",
            "tax",
            "posting_date",
            "transaction_number",
            "auth_number",
            "card_last4",
            "pre_tax",
            "page",
            "category",
            "status",
            "status_reason",
            "edited_by",
            "edited_at",
            "quantity",
            "unit_price",
            "excluded_by_operator",
        )
        read_only_fields = fields


class ValidationIssueSerializer(serializers.ModelSerializer[ValidationIssue]):
    class Meta:
        model = ValidationIssue
        fields = (
            "id",
            "rule_code",
            "severity",
            "field_key",
            "line_no",
            "message",
            "resolved",
            "resolved_by",
            "resolved_at",
        )
        read_only_fields = fields


class ExtractionResultSerializer(serializers.ModelSerializer[ExtractionResult]):
    doc_type = serializers.CharField(source="document.effective_doc_type", read_only=True)
    document_status = serializers.CharField(source="document.status", read_only=True)
    # Not named "fields": that would shadow Serializer.fields.
    header_fields = ExtractedFieldSerializer(source="fields", many=True, read_only=True)
    lines = ExtractedLineSerializer(many=True, read_only=True)
    issues = ValidationIssueSerializer(many=True, read_only=True)

    class Meta:
        model = ExtractionResult
        fields = (
            "id",
            "version",
            "doc_type",
            "document_status",
            "extraction_method",
            "provider",
            "model_name",
            "prompt_version",
            "duration_ms",
            "created_at",
            "header_fields",
            "lines",
            "issues",
            "classification",
        )
        read_only_fields = fields

    def to_representation(self, instance: ExtractionResult) -> dict[str, Any]:
        """Card statements add ``CardReport`` keys; every other result is unchanged."""
        data: dict[str, Any] = super().to_representation(instance)
        kept = instance.lines.filter(excluded_by_operator=False)
        report = card_statement.build_report(instance, instance.fields.all(), kept)
        if report is not None:
            data.update(report.as_dict())
        # Section 8: the same-value questions and the operator's answers.
        data["same_value_decisions"] = [
            same_value_data(decision) for decision in same_value.decisions(instance)
        ]
        return data


def same_value_data(decision: SameValueDecision) -> dict[str, Any]:
    return {
        "id": str(decision.pk),
        "decision_id": decision.decision_id,
        "kind": decision.kind,
        "strong": decision.strong,
        "message": same_value.message(decision),
        "amount": None if decision.amount is None else str(decision.amount),
        "side": decision.side,
        "entries": decision.entries,
        "choices": [value for value, _, allowed in same_value.choices_for(decision) if allowed],
        "status": decision.status,
        "choice": decision.choice,
        "kept": decision.kept,
        "excluded": decision.excluded,
        "decided_by": str(decision.decided_by_id) if decision.decided_by_id else None,
        "decided_at": decision.decided_at.isoformat() if decision.decided_at else None,
        "balance_check_after_choice": decision.balance_check_after_choice,
    }


class AuditEntrySerializer(serializers.ModelSerializer[AuditLog]):
    actor = serializers.SerializerMethodField()

    class Meta:
        model = AuditLog
        fields = ("id", "timestamp", "action", "actor", "metadata")
        read_only_fields = fields

    def get_actor(self, obj: AuditLog) -> str:
        """Display name; "System" for worker actions."""
        if obj.actor is None:
            return "System"
        full_name = str(getattr(obj.actor, "get_full_name", lambda: "")())
        return full_name or str(obj.actor.get_username())


class PagesSerializer(serializers.Serializer[None]):
    count = serializers.IntegerField()


# ---------------------------------------------------------------- edit inputs


class FieldEditSerializer(serializers.Serializer[None]):
    value = serializers.CharField(allow_blank=True, max_length=500, trim_whitespace=True)


def _money(**kwargs: Any) -> serializers.DecimalField:
    return serializers.DecimalField(
        max_digits=14, decimal_places=2, required=False, allow_null=True, **kwargs
    )


class LineEditSerializer(serializers.Serializer[None]):
    """Typed line values. Statement amounts are derived from debit/credit server-side."""

    date = serializers.DateField(required=False, allow_null=True)
    description = serializers.CharField(required=False, allow_blank=True, max_length=1000)
    debit = _money(min_value=0)
    credit = _money(min_value=0)
    amount = _money()
    balance = _money()
    tax = _money()
    posting_date = serializers.DateField(required=False, allow_null=True)
    transaction_number = serializers.CharField(required=False, allow_blank=True, max_length=64)
    card_last4 = serializers.RegexField(r"^\d{4}$", required=False, allow_blank=True)
    pre_tax = _money()
    category = serializers.CharField(required=False, allow_blank=True, max_length=128)
    quantity = serializers.DecimalField(
        max_digits=14, decimal_places=4, required=False, allow_null=True
    )
    unit_price = serializers.DecimalField(
        max_digits=14, decimal_places=4, required=False, allow_null=True
    )


class IssueResolveSerializer(serializers.Serializer[None]):
    resolved = serializers.BooleanField()


# --------------------------------------------------------------- action inputs


class ApproveSerializer(serializers.Serializer[None]):
    acknowledge_errors = serializers.BooleanField(default=False)
    note = serializers.CharField(required=False, allow_blank=True, max_length=500, default="")


class RejectSerializer(serializers.Serializer[None]):
    reason = serializers.CharField(max_length=500)


class ClarifySerializer(serializers.Serializer[None]):
    question = serializers.CharField(max_length=500)


class SameValueDecideSerializer(serializers.Serializer[None]):
    choice = serializers.ChoiceField(
        choices=["keep_a", "keep_b", "keep_both", "keep_selected", "review_later"]
    )
    keep = serializers.ListField(
        child=serializers.CharField(max_length=64), required=False, max_length=200
    )


class MarkDuplicateSerializer(serializers.Serializer[None]):
    duplicate_of = serializers.UUIDField(required=False, allow_null=True, default=None)


class ChatTurnSerializer(serializers.Serializer[None]):
    role = serializers.ChoiceField(choices=["user", "assistant"])
    content = serializers.CharField(max_length=4000, trim_whitespace=True)


class ChatRequestSerializer(serializers.Serializer[None]):
    """One question about the user's documents, with the conversation so far (the client
    keeps it; nothing is stored on the server)."""

    message = serializers.CharField(max_length=2000)
    history = ChatTurnSerializer(many=True, required=False, default=list)


class ChatSourceSerializer(serializers.Serializer[None]):
    tool = serializers.CharField()
    arguments = serializers.DictField()
    result = serializers.JSONField()


class ChatAnswerSerializer(serializers.Serializer[None]):
    answer = serializers.CharField()
    model = serializers.CharField()
    sources = ChatSourceSerializer(many=True)
    unverified_numbers = serializers.ListField(
        child=serializers.CharField(),
        help_text="Numbers in the answer that nothing looked up contains: check them.",
    )
    documents = serializers.ListField(
        child=serializers.DictField(child=serializers.CharField()),
        help_text="The documents looked up: id and file.",
    )
    transactions_table = serializers.DictField(
        allow_null=True,
        help_text="For a question about a statement's transactions: every row (up to "
        "CHAT_TABLE_MAX_ROWS), with the highest and lowest debit and credit marked. "
        "Read from the database, not written by the model.",
    )
    history_entry = ChatTurnSerializer(
        help_text="The assistant turn to send back in history: the answer and a note naming "
        "the documents looked up, so a follow-up question finds the same document."
    )
