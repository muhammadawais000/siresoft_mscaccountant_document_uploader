from rest_framework.throttling import UserRateThrottle

from document_intake.conf import intake_settings


class UploadRateThrottle(UserRateThrottle):
    """Per-user upload limit; rate set by ``DEFAULT_THROTTLE_RATES["intake_upload"]``."""

    scope = "intake_upload"


class ChatRateThrottle(UserRateThrottle):
    """Per-user limit on questions to the model; rate from ``CHAT_RATE`` ("30/minute")."""

    scope = "intake_chat"

    def get_rate(self) -> str | None:
        return str(intake_settings.CHAT_RATE) or None
