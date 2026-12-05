"""CELERY_CONCURRENCY above 1: one document is never extracted twice at the same time."""

from __future__ import annotations

import threading
import uuid

import pytest
from django.db import connection, connections

from document_intake.models import DocType, DocumentStatus
from document_intake.services import extraction
from document_intake.services.extraction import one_at_a_time, run_extraction
from document_intake.tests.factories import DocumentFactory
from document_intake.tests.fakes import BANK_STATEMENT, FakeProvider
from document_intake.tests.unit.test_sources import statement_pdf

pytestmark = pytest.mark.skipif(
    connection.vendor != "postgresql", reason="the lock is a PostgreSQL advisory lock"
)


def _held_elsewhere(document_id: str) -> bool:
    """Can another database session take this document's lock right now?"""
    other = connections.create_connection("default")
    try:
        with other.cursor() as cursor:
            digest = extraction.hashlib.blake2b(document_id.encode(), digest_size=8).digest()
            key = int.from_bytes(digest, "big", signed=True)
            cursor.execute("SELECT pg_try_advisory_lock(%s)", [key])
            taken = cursor.fetchone()[0]
            if taken:
                cursor.execute("SELECT pg_advisory_unlock(%s)", [key])
            return not taken
    finally:
        other.close()


@pytest.mark.django_db(transaction=True)
def test_the_lock_is_held_while_running_and_released_after() -> None:
    document_id = str(uuid.uuid4())
    with one_at_a_time(document_id):
        assert _held_elsewhere(document_id)
        assert not _held_elsewhere(str(uuid.uuid4()))  # other documents run freely
    assert not _held_elsewhere(document_id)


@pytest.mark.django_db(transaction=True)
def test_the_lock_is_released_when_extraction_fails() -> None:
    document_id = str(uuid.uuid4())
    with pytest.raises(RuntimeError), one_at_a_time(document_id):
        raise RuntimeError("model down")
    assert not _held_elsewhere(document_id)


@pytest.mark.django_db(transaction=True)
def test_a_second_run_of_the_same_document_waits_then_skips() -> None:
    document = DocumentFactory(content=statement_pdf(), doc_type=DocType.BANK_STATEMENT)
    document_id = str(document.pk)
    results: list[object] = []

    def second_run() -> None:
        try:
            results.append(run_extraction(document_id, FakeProvider(BANK_STATEMENT)))
        finally:
            connections.close_all()

    with one_at_a_time(document_id):  # the first run, still working
        thread = threading.Thread(target=second_run)
        thread.start()
        thread.join(timeout=2)
        assert thread.is_alive()  # the second run waits for the lock
        extraction._extract(document_id, FakeProvider(BANK_STATEMENT))
    thread.join(timeout=30)
    assert not thread.is_alive()
    document.refresh_from_db()
    assert document.status == DocumentStatus.NEEDS_REVIEW
    assert results == [None]  # found the document done: skipped, as with one process
    assert document.results.count() == 1
