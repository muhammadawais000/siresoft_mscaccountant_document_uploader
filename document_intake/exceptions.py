"""Exception hierarchy for the intake module.

Messages here may reach API clients, so they must never contain document contents,
amounts or extracted text.
"""


class IntakeError(Exception):
    """Base class for all intake errors."""

    code = "intake_error"


class UploadRejected(IntakeError):
    """The uploaded file failed validation (type, size, content)."""

    code = "upload_rejected"


class InvalidTransition(IntakeError):
    """A document status change that the lifecycle does not allow."""

    code = "invalid_transition"


class ExtractionError(IntakeError):
    """Extraction failed in a way that retrying may fix."""

    code = "extraction_error"


class ProviderUnavailable(ExtractionError):
    """The model provider could not be reached or timed out."""

    code = "provider_unavailable"


class MalformedModelOutput(ExtractionError):
    """The model returned output that is not valid JSON or does not match the schema."""

    code = "malformed_model_output"


class ContextTooSmall(ExtractionError):
    """The request (page images and prompt) is larger than the model's context window.

    ``requested`` and ``available`` are token counts as the provider gave them."""

    code = "context_too_small"

    def __init__(self, message: str, *, requested: int, available: int) -> None:
        super().__init__(message)
        self.requested = requested
        self.available = available


class DocumentTooLarge(IntakeError):
    """The document has more pages than MAX_PAGES."""

    code = "document_too_large"


class PortalExportFailed(IntakeError):
    """The portal did not take the exported document (not reachable, or refused it)."""

    code = "portal_export_failed"


class PortalLinkInvalid(IntakeError):
    """The portal does not know the Scan code (used, expired or wrong)."""

    code = "portal_link_invalid"


class PortalUnavailable(IntakeError):
    """The portal could not be reached, or answered with an error, for a Scan code."""

    code = "portal_unavailable"


class ApprovalBlocked(IntakeError):
    """Approval refused: unresolved errors and the reviewer did not acknowledge them."""

    code = "approval_blocked"
