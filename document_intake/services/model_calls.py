"""A wrapper around the configured provider (Qwen on Ollama) that records every call.

It changes nothing about the call itself: same model, same request, same errors. It only
notes why the call was made, for which page, how long it took and the token counts the
engine reports, in the result's ``ExtractionRecord``. Statement content is never logged.
"""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Iterator
from contextlib import contextmanager

from document_intake.extraction.quality import ExtractionRecord, ModelCall
from document_intake.providers.base import ExtractionProvider, ModelRequest, ModelResponse

logger = logging.getLogger(__name__)

_PAGE = re.compile(r"(?:This is page|lines are from page) (\d+)")


def _purpose(request: ModelRequest) -> str:
    if "Read only the statement's account summary" in request.user:
        return "summary"
    if "These lines are from page" in request.user:
        return "missed_rows"
    return "page"


class RecordingProvider(ExtractionProvider):
    def __init__(self, inner: ExtractionProvider, record: ExtractionRecord) -> None:
        self.inner = inner
        self.record = record
        self.name = inner.name
        self._purpose: str | None = None

    def model_for(self, *, vision: bool) -> str:
        return self.inner.model_for(vision=vision)

    @contextmanager
    def purpose(self, purpose: str) -> Iterator[None]:
        """Calls inside the block are recorded with this purpose ("fallback_page")."""
        before, self._purpose = self._purpose, purpose
        try:
            yield
        finally:
            self._purpose = before

    def complete_json(self, request: ModelRequest) -> ModelResponse:
        started = time.monotonic()
        response = self.inner.complete_json(request)
        page = _PAGE.search(request.user)
        call = ModelCall(
            purpose=self._purpose or _purpose(request),
            page=int(page[1]) if page else 0,
            duration_ms=response.duration_ms or int((time.monotonic() - started) * 1000),
            model=response.model_name,
            prompt_tokens=response.prompt_tokens,
            output_tokens=response.output_tokens,
        )
        self.record.calls.append(call)
        logger.info("model call", extra=call.as_dict())
        return response
