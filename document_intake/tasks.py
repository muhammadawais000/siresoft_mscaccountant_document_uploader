"""Celery tasks."""

from __future__ import annotations

import logging
from typing import Any

from celery import shared_task
from celery.signals import worker_ready

from document_intake.conf import intake_settings
from document_intake.exceptions import IntakeError, MalformedModelOutput, ProviderUnavailable
from document_intake.services.extraction import mark_failed, run_extraction

logger = logging.getLogger(__name__)

RETRYABLE = (ProviderUnavailable, MalformedModelOutput)


@shared_task(bind=True, name="document_intake.extract_document", acks_late=True)
def extract_document(self: Any, document_id: str) -> None:
    """Extract one document. Idempotent; safe to re-deliver.

    Provider outages and malformed output are retried with exponential backoff; after
    TASK_MAX_RETRIES (or immediately for permanent errors) the document is marked
    ``failed`` with a reason an operator can act on.
    """
    try:
        run_extraction(document_id)
    except RETRYABLE as exc:
        retries = self.request.retries
        if not self.request.is_eager and retries < intake_settings.TASK_MAX_RETRIES:
            countdown = intake_settings.TASK_RETRY_BACKOFF_SECONDS * (2**retries)
            logger.warning(
                "extraction will retry",
                extra={"document_id": document_id, "retry": retries + 1, "error": exc.code},
            )
            raise self.retry(exc=exc, countdown=countdown) from exc
        mark_failed(document_id, str(exc))
    except IntakeError as exc:
        mark_failed(document_id, str(exc))
    except Exception:
        logger.exception("unexpected extraction error", extra={"document_id": document_id})
        mark_failed(document_id, "Unexpected error during extraction. See worker logs.")


# ----------------------------------------------------------------------- the MSC portal


@shared_task(bind=True, name="document_intake.portal_download", acks_late=True)
def portal_download(self: Any, link_id: str) -> None:
    """Fetch a document the portal opened with Scan; try again on a network or server error.

    After PORTAL_DOWNLOAD_RETRY_SECONDS run out, the waiting page shows "Try again".
    """
    from document_intake.services import portal

    try:
        outcome = portal.download_once(link_id)
    except Exception:
        logger.exception("unexpected portal download error", extra={"portal_link": link_id})
        portal.give_up_download(link_id, "Unexpected error while fetching the document.")
        return
    if outcome != "retry":
        return
    delays = tuple(intake_settings.PORTAL_DOWNLOAD_RETRY_SECONDS)
    retries = self.request.retries
    if not self.request.is_eager and retries < len(delays):
        raise self.retry(countdown=int(delays[retries]))
    portal.give_up_download(link_id)


@shared_task(name="document_intake.portal_send", acks_late=True)
def portal_send(send_id: str) -> None:
    """Send one Excel from the outbox; queue the next try until the portal confirms it."""
    from celery import current_task

    from document_intake.services import portal

    try:
        wait = portal.deliver_once(send_id)
    except Exception:
        logger.exception("unexpected portal send error", extra={"portal_send": send_id})
        wait = float(intake_settings.PORTAL_SEND_RETRY_SECONDS[0])
    eager = bool(current_task and current_task.request.is_eager)
    if wait is not None and not eager:
        portal_send.apply_async((send_id,), countdown=wait)


@worker_ready.connect
def _resume_portal_sends(**_: Any) -> None:
    """A restarted worker picks up every Excel still waiting for the portal."""
    from document_intake.services import portal

    try:
        count = portal.resume_sends()
    except Exception:
        logger.exception("could not resume portal sends")
        return
    if count:
        logger.info("portal sends resumed", extra={"count": count})
