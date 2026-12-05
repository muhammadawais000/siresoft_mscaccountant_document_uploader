"""Scans and photos: OCR reads the image separately and checks the vision model's numbers."""

import copy
import json
import stat
import sys

import pytest
from django.urls import reverse

from document_intake.extraction import sources
from document_intake.models import DocType, ExtractionMethod
from document_intake.services.extraction import prepare_input, run_extraction
from document_intake.tests.card_fixtures import (
    SCOTIA_PAGES,
    SCOTIA_TEXT,
    PageProvider,
    page,
    row,
)
from document_intake.tests.conftest import make_image
from document_intake.tests.factories import DocumentFactory
from document_intake.tests.fakes import RECEIPT, FakeProvider

pytestmark = pytest.mark.django_db


@pytest.fixture
def fake_ocr(tmp_path, settings):
    """Point OCR_COMMAND at a script that answers each page with the next given text."""

    def install(pages: list[str], exit_code: int = 0, sparse: str = "") -> None:
        """``sparse``: what the second reading (mode 11) answers for every page."""
        (tmp_path / "pages.json").write_text(json.dumps(pages))
        (tmp_path / "sparse.txt").write_text(sparse)
        script = tmp_path / "fake-tesseract"
        script.write_text(
            f"#!{sys.executable}\n"
            "import json, pathlib, sys\n"
            "here = pathlib.Path(__file__).parent\n"
            "pages = json.loads((here / 'pages.json').read_text())\n"
            "counter = here / 'n'\n"
            "n = int(counter.read_text()) if counter.exists() else 0\n"
            "sys.stdin.buffer.read()\n"
            "if sys.argv[sys.argv.index('--psm') + 1] == '11':\n"
            "    sys.stdout.write((here / 'sparse.txt').read_text())\n"
            "    sys.exit(0)\n"
            "sys.stdout.write(pages[min(n, len(pages) - 1)])\n"
            "counter.write_text(str(n + 1))\n"
            f"sys.exit({exit_code})\n"
        )
        script.chmod(script.stat().st_mode | stat.S_IEXEC)
        # This fake answers in the order it is called, so pages are read one at a time
        # here; reading pages at once is tested in unit/test_ocr_parallel.py.
        settings.DOCUMENT_INTAKE = {
            **settings.DOCUMENT_INTAKE,
            "OCR_COMMAND": str(script),
            "OCR_PARALLEL_PAGES": 1,
        }

    return install


def test_photo_gets_ocr_text_that_is_not_sent_to_the_model(fake_ocr) -> None:
    fake_ocr(["SUBTOTAL 100.00\nHST 13.00\nTOTAL 113.00"])
    prepared = prepare_input(make_image(), "image/png")
    assert prepared.method == ExtractionMethod.VISION_OCR
    assert "TOTAL 113.00" in prepared.ocr_text
    assert prepared.text == ""  # the model gets the image, not the OCR text


def test_without_ocr_the_vision_model_stands_alone(settings) -> None:
    settings.DOCUMENT_INTAKE = {**settings.DOCUMENT_INTAKE, "OCR_COMMAND": "/no/such/tesseract"}
    prepared = prepare_input(make_image(), "image/png")
    assert prepared.method == ExtractionMethod.VISION
    assert prepared.ocr_text == ""


def test_failing_or_empty_ocr_is_skipped(fake_ocr) -> None:
    fake_ocr(["TOTAL 113.00"], exit_code=1)
    assert sources.ocr_images([make_image()]) == ""
    fake_ocr(["xxxxxxxx\n   "])
    assert sources.ocr_images([make_image()]) == ""


def _receipt_photo(user, ocr_text, fake_ocr):
    fake_ocr([ocr_text])
    doc = DocumentFactory(
        uploaded_by=user,
        content=make_image(),
        mime_type="image/png",
        original_filename="receipt.png",
        doc_type=DocType.RECEIPT,
    )
    run_extraction(doc.id, FakeProvider(RECEIPT))
    doc.refresh_from_db()
    return doc


def test_receipt_photo_amounts_found_by_ocr(user, fake_ocr) -> None:
    doc = _receipt_photo(
        user, "Screws 50.00\nDrill bit 50.00\nSUBTOTAL 100.00\nHST 13.00\nTOTAL 113.00", fake_ocr
    )
    result = doc.latest_result()
    assert result.extraction_method == ExtractionMethod.VISION_OCR
    assert not result.issues.filter(rule_code="value_not_in_text").exists()


def test_receipt_photo_total_the_ocr_does_not_see_is_flagged(user, fake_ocr) -> None:
    doc = _receipt_photo(user, "SUBTOTAL 100.00\nHST 13.00\nTOTAL 118.00", fake_ocr)
    issue = doc.latest_result().issues.get(rule_code="value_not_in_text")
    assert issue.field_key == "total"
    assert "113.00 is not in the document text" in issue.message


def _card_photo(user, ocr_text, fake_ocr, missed=None):
    fake_ocr([ocr_text])
    doc = DocumentFactory(
        uploaded_by=user,
        content=make_image(),
        mime_type="image/png",
        original_filename="statement.png",
        doc_type=DocType.CREDIT_CARD_STATEMENT,
    )
    run_extraction(doc.id, PageProvider(copy.deepcopy(SCOTIA_PAGES), missed))
    doc.refresh_from_db()
    return doc


def test_card_statement_photo_is_checked_like_a_pdf(auth_client, user, fake_ocr) -> None:
    doc = _card_photo(user, "\n".join(SCOTIA_TEXT[0]), fake_ocr)
    data = auth_client.get(reverse("document_intake_api:document-result", args=[doc.id])).json()
    assert data["extraction_method"] == ExtractionMethod.VISION_OCR
    assert data["status"] == "ok", data["warnings"]
    assert data["checks"]["rows_ok"] is True  # rows counted in the OCR text
    assert data["checks"]["closing_ok"] is True
    assert any("checked against text read with OCR" in n for n in data["notes"])


def test_card_statement_photo_where_ocr_and_model_disagree(auth_client, user, fake_ocr) -> None:
    text = "\n".join(SCOTIA_TEXT[0]).replace("SHOP ONE OTTAWA ON 25.00", "SHOP ONE OTTAWA ON 26.00")
    # The OCR line "26.00" matches no row, so it is asked for again; nothing comes back.
    doc = _card_photo(user, text, fake_ocr, missed={1: page([])})
    data = auth_client.get(reverse("document_intake_api:document-result", args=[doc.id])).json()
    assert data["status"] == "needs_review"
    line = next(x for x in data["lines"] if x["debit"] == "25.00")
    assert "not found in the PDF text" in line["status_reason"]


def test_ocr_row_count_that_differs_asks_for_a_look(auth_client, user, fake_ocr) -> None:
    """OCR joined two rows into one line: a look is asked for, approval is not blocked."""
    lines = list(SCOTIA_TEXT[0])
    i = next(n for n, x in enumerate(lines) if x.startswith("003 "))
    lines[i - 1 : i + 1] = [lines[i - 1] + " " + lines[i]]
    doc = _card_photo(user, "\n".join(lines), fake_ocr)
    data = auth_client.get(reverse("document_intake_api:document-result", args=[doc.id])).json()
    assert data["checks"]["rows_ok"] is None
    assert data["status"] == "needs_review"
    rows_issue = next(i for i in data["issues"] if i["rule_code"].startswith("card_rows"))
    assert rows_issue["severity"] == "warning"


def test_ocr_and_model_disagree_on_a_sign(auth_client, user, fake_ocr) -> None:
    pages = copy.deepcopy(SCOTIA_PAGES)
    payment = next(r for r in pages[1]["transactions"] if "PAYMENT" in r["description"])
    payment.update(amount="100.00", amount_raw="100.00")  # the model lost the minus
    fake_ocr(["\n".join(SCOTIA_TEXT[0])])
    doc = DocumentFactory(
        uploaded_by=user,
        content=make_image(),
        mime_type="image/png",
        original_filename="statement.png",
        doc_type=DocType.CREDIT_CARD_STATEMENT,
    )
    run_extraction(doc.id, PageProvider(pages))
    data = auth_client.get(reverse("document_intake_api:document-result", args=[doc.id])).json()
    assert [r["amount"] for r in data["credits"]] == ["100.00"]  # OCR's "100.00-" was used
    assert data["status"] == "needs_review"
    assert any("OCR and the model disagree on the sign" in w for w in data["warnings"])


# ------------------------------------------------------- sharper OCR for scanned PDFs


def test_the_second_reading_adds_only_the_amounts_the_first_missed(fake_ocr) -> None:
    fake_ocr(["NEW BALANCE $3,337.91"], sparse="NEW\nBALANCE\n$3,337.91\n$7,261.53\n$0.00\nAPR")
    text = sources.ocr_images([make_image()])
    assert text.splitlines()[1:] == [
        "NEW BALANCE $3,337.91",
        f"{sources.EXTRA_AMOUNTS_LABEL} $7,261.53 $0.00 ]",
    ]


def test_the_second_reading_can_be_turned_off(fake_ocr, settings) -> None:
    fake_ocr(["NEW BALANCE $3,337.91"], sparse="$7,261.53")
    settings.DOCUMENT_INTAKE = {**settings.DOCUMENT_INTAKE, "OCR_AMOUNTS_PAGE_MODE": 0}
    assert "7,261.53" not in sources.ocr_images([make_image()])


def test_a_scanned_pdf_is_read_by_ocr_at_its_own_resolution(monkeypatch, settings) -> None:
    """Not the small page images the model gets (INTAKE_MAX_IMAGE_EDGE_PX)."""
    from document_intake.tests.unit.test_sources import scanned_pdf

    settings.DOCUMENT_INTAKE = {**settings.DOCUMENT_INTAKE, "OCR_DPI": 250}
    rendered = []

    def pngs(data: bytes, dpi: int):
        rendered.append(dpi)
        yield make_image()

    def small_images(images):
        raise AssertionError("OCR read the model's page images")

    monkeypatch.setattr(sources, "_pdf_pngs", pngs)
    monkeypatch.setattr(sources, "ocr_images", small_images)
    monkeypatch.setattr(sources, "_read_page", lambda png: "TOTAL 113.00")
    prepared = prepare_input(scanned_pdf(1), "application/pdf")
    assert rendered == [250]
    assert prepared.method == ExtractionMethod.VISION_OCR
    assert "TOTAL 113.00" in prepared.ocr_text


def test_an_unreadable_scan_for_ocr_leaves_the_model_alone(monkeypatch) -> None:
    from document_intake.exceptions import ExtractionError

    def broken(data: bytes, dpi: int):
        raise ExtractionError("The PDF is encrypted or cannot be read.")
        yield b""  # pragma: no cover

    monkeypatch.setattr(sources, "_pdf_pngs", broken)
    assert sources.ocr_pdf_text(b"%PDF") == ""


def test_a_card_value_ocr_does_not_see_names_the_ocr_text(auth_client, user, fake_ocr) -> None:
    missed = {1: page([])}
    pages = copy.deepcopy(SCOTIA_PAGES)
    pages[1]["summary"]["previous_balance"] = "-$212.34"  # misread
    # OCR read no summary label, so the model's summary is the one in use (and checked).
    rows = [x for x in SCOTIA_TEXT[0] if x[:3].isdigit() or x.startswith("SUB-TOTAL")]
    fake_ocr(["\n".join(rows)])
    doc = DocumentFactory(
        uploaded_by=user,
        content=make_image(),
        mime_type="image/png",
        original_filename="statement.png",
        doc_type=DocType.CREDIT_CARD_STATEMENT,
    )
    run_extraction(doc.id, PageProvider(pages, missed))
    data = auth_client.get(reverse("document_intake_api:document-result", args=[doc.id])).json()
    flagged = [w for w in data["warnings"] if "212.34 is not printed" in w]
    assert flagged, data["warnings"]
    assert all("in the scan's OCR text" in w and "PDF" not in w for w in flagged)


# A scan laid out like RBC's Avion Visa (invented names and amounts). OCR misses the
# amounts of the shaded summary box; the model read the rate chart's balance as purchases
# and the minimum payment as payments.
RATE_CHART_SCAN = "\n".join(
    [
        "NORTHERN CARD CO VISA BUSINESS 1 OF 1",
        "PREVIOUS STATEMENT BALANCE",
        "DATE ACTIVITY DESCRIPTION AMOUNT ($)",
        "APR07 APR07 PAYMENT - THANK YOU -$1,000.00",
        "APR27 APR27 PURCHASE INTEREST 19.99% $25.00",
        "NEW BALANCE $1,025.00",
        "INTEREST RATE CHART",
        "Description Rate (%) Remaining Balance** Expiry Date",
        "Purchases & Fees 19.99 $975.00",
        "Previous Statement Balance",
        "Payments & credits",
        "Purchases & debits",
        "Interest",
        "Fees",
        "NEW BALANCE MINIMUM PAYMENT PAYMENT DUE DATE AMOUNT PAID",
        "$1,025.00 $40.00 MAY 22, 2026 $",
        "[More amounts read by OCR: $2,000.00 $0.00 ]",
    ]
)


def _rate_chart_scan(user, fake_ocr):
    model = page(
        [
            row("APR 07", "APR 07", "PAYMENT - THANK YOU", "-$1,000.00"),
            row("APR 27", "APR 27", "PURCHASE INTEREST 19.99%", "$25.00"),
        ],
        institution="Northern Card Co",
        previous_balance="$2,000.00",
        new_balance="$1,025.00",
        purchases_and_other_charges="$975.00",  # the rate chart's balance
        net_purchases="$975.00",
        payments="$40.00",  # the minimum payment
        interest="$25.00",
    )
    fake_ocr([RATE_CHART_SCAN])
    doc = DocumentFactory(
        uploaded_by=user,
        content=make_image(),
        mime_type="image/png",
        original_filename="statement.png",
        doc_type=DocType.CREDIT_CARD_STATEMENT,
    )
    run_extraction(doc.id, PageProvider({1: model}))
    return doc


def test_a_rate_chart_balance_and_the_minimum_payment_are_not_totals(
    auth_client, user, fake_ocr
) -> None:
    doc = _rate_chart_scan(user, fake_ocr)
    data = auth_client.get(reverse("document_intake_api:document-result", args=[doc.id])).json()
    summary = doc.latest_result().structured_data["summary"]
    assert summary["purchases_and_other_charges"] is None  # dropped when it was read
    assert summary["fees"] is None  # not the chart's rate 19.99
    assert data["checks"]["closing_ok"] is True
    assert data["checks"]["credits_ok"] is None  # 40.00 not used: the rows decide
    assert data["checks"]["debits_ok"] is None
    assert not any("add up to" in w for w in data["warnings"]), data["warnings"]
    assert not any("975.00" in w or "40.00" in w for w in data["warnings"]), data["warnings"]
    assert any("payments 40.00" in n and "1,000.00" in n for n in data["notes"]), data["notes"]
