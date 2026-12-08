"""Show how a PDF of several invoices or receipts would be split, without the model.

Usage: ``python manage.py inspect_split path/to/file.pdf``

For each page: what the text (PDF text layer, else OCR with the configured engine) shows
of a heading, a total, a page count and an invoice number, then the documents the file
would be split into. Nothing is stored and nothing is sent anywhere. The output shows
lines of the document: run it on the server, for the operator only.
"""

from __future__ import annotations

import io
from pathlib import Path
from typing import Any

from django.core.management.base import BaseCommand, CommandError, CommandParser

from document_intake.exceptions import IntakeError
from document_intake.extraction import page_split, sources
from document_intake.extraction import statement_processor as processor


def _first_line(text: str, pattern: Any) -> str:
    for line in text.splitlines():
        if pattern.search(line):
            return line.strip()[:90]
    return "-"


class Command(BaseCommand):
    help = "Show how a multi-invoice PDF would be split (no model call, nothing stored)."

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("pdf", help="Path to the PDF")
        parser.add_argument(
            "--text", action="store_true", help="Also print each page's text as read"
        )

    def handle(self, *args: Any, **options: Any) -> None:
        path = Path(options["pdf"])
        if not path.is_file():
            raise CommandError(f"No such file: {path}")
        data = path.read_bytes()
        out = self.stdout.write
        try:
            pdf = sources.read_pdf_text(io.BytesIO(data))
            if pdf.has_text_layer():
                out("Read from: PDF text layer")
                text = pdf.text
            else:
                out("Read from: OCR (a scan; this may take a while)")
                text = sources.ocr_pdf_text(data)
        except IntakeError as exc:
            raise CommandError(str(exc)) from exc
        pages = processor.split_pages(text)
        if not pages:
            raise CommandError("No text could be read: the file would be read as one document.")
        for number, page in enumerate(pages, 1):
            out(f"\n--- Page {number} ({sources.readable_chars(page)} characters)")
            out(f"  heading (starts a document): {page_split.starts_document(page)}")
            out(f"    {_first_line(page, page_split.HEADING)}")
            out(f"  header block (Bill To + Invoice #/Date): {page_split.header_block(page)}")
            out(f"  total with an amount: {page_split.has_total(page)}")
            out(f"    {_first_line(page, page_split.TOTAL)}")
            out(f"  page count: {page_split.page_of(page) or '-'}")
            out(f"  CONTINUED at the foot (next page joins): {page_split.continues_on_next(page)}")
            out(f"  invoice number: {page_split.invoice_number(page) or '-'}")
            if options["text"]:
                out("  text:")
                for line in page.splitlines():
                    out(f"    | {line}")
        groups = page_split.page_groups(pages)
        out("")
        if len(groups) < 2:
            out("Result: one document (not split).")
        else:
            labels = ", ".join(page_split.pages_label(group) for group in groups)
            out(f"Result: {len(groups)} documents: {labels}")
