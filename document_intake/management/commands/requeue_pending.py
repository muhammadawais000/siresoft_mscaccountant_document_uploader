"""``manage.py requeue_pending``: queue again what was waiting when the queue was lost.

For a move to another server or a new Redis: the database still says a document is to be
read (or fetched from the portal), but no task for it exists. Safe at any time: a task for
work already done does nothing. Excels waiting for the portal need nothing here; the worker
queues them whenever it starts.
"""

from typing import Any

from django.core.management.base import BaseCommand

from document_intake.models import Document, DocumentStatus, PortalDocument, PortalDocumentState
from document_intake.tasks import extract_document, portal_download


class Command(BaseCommand):
    help = "Queue documents and portal downloads that are still waiting."

    def handle(self, *args: Any, **options: Any) -> None:
        documents = list(
            Document.objects.filter(
                status__in=[DocumentStatus.UPLOADED, DocumentStatus.PROCESSING]
            ).values_list("pk", flat=True)
        )
        for pk in documents:
            extract_document.delay(str(pk))
        links = list(
            PortalDocument.objects.filter(
                state=PortalDocumentState.WAITING, document__isnull=True
            ).values_list("pk", flat=True)
        )
        for pk in links:
            portal_download.delay(str(pk))
        self.stdout.write(f"Queued {len(documents)} documents, {len(links)} portal downloads.")
