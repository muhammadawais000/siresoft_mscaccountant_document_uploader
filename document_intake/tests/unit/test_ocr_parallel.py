"""OCR_PARALLEL_PAGES: the pages of one scan read by Tesseract at the same time.

The text must be exactly what reading page by page gives; only the time changes.
"""

from __future__ import annotations

import stat
import subprocess
import sys
import threading
import time

import pytest

from document_intake.extraction import sources

PAGES = [f"Page{n}text" for n in range(1, 10)]


@pytest.fixture
def echo_ocr(tmp_path, settings):
    """A Tesseract that "reads" each page as the bytes it is given (so the answer depends
    on the page, not on the order of the calls), a little slowly."""
    script = tmp_path / "echo-tesseract"
    script.write_text(
        f"#!{sys.executable}\n"
        "import sys, time\n"
        "page = sys.stdin.buffer.read().decode()\n"
        "time.sleep(0.05)\n"
        "mode = sys.argv[sys.argv.index('--psm') + 1]\n"
        "if mode == '11':\n"
        "    sys.exit(0)\n"
        "if sys.argv[-1] == 'tsv':\n"
        "    print('level\\tpage_num\\tblock_num\\tpar_num\\tline_num\\tword_num\\t'\n"
        "          'left\\ttop\\twidth\\theight\\tconf\\ttext')\n"
        "    print(f'5\\t1\\t1\\t1\\t1\\t1\\t10\\t10\\t50\\t20\\t96\\t{page}')\n"
        "else:\n"
        "    sys.stdout.write(page)\n"
    )
    script.chmod(script.stat().st_mode | stat.S_IEXEC)

    def use(parallel: int) -> None:
        settings.DOCUMENT_INTAKE = {
            **settings.DOCUMENT_INTAKE,
            "OCR_COMMAND": str(script),
            "OCR_PARALLEL_PAGES": parallel,
        }

    return use


def test_pages_at_once_read_the_same_text_in_page_order(echo_ocr) -> None:
    images = [page.encode() for page in PAGES]
    echo_ocr(1)
    one_at_a_time = sources.ocr_images(images)
    echo_ocr(4)
    at_once = sources.ocr_images(images)
    assert at_once == one_at_a_time
    assert at_once.index("Page1text") < at_once.index("Page2text") < at_once.index("Page9text")
    assert "--- Page 9 ---\nPage9text" in at_once


def test_word_positions_of_a_scan_come_back_in_page_order(echo_ocr, monkeypatch) -> None:
    monkeypatch.setattr(sources, "_pdf_pngs", lambda data, dpi: iter(p.encode() for p in PAGES))
    echo_ocr(4)
    pages = sources.ocr_pdf_words(b"%PDF")
    assert [page[0]["text"] for page in pages] == PAGES


def test_up_to_the_setting_pages_run_at_once(settings) -> None:
    settings.DOCUMENT_INTAKE = {**settings.DOCUMENT_INTAKE, "OCR_PARALLEL_PAGES": 3}
    lock = threading.Lock()
    running = most = 0

    def read(png: bytes) -> str:
        nonlocal running, most
        with lock:
            running += 1
            most = max(most, running)
        time.sleep(0.05)
        with lock:
            running -= 1
        return png.decode()

    assert sources.each_page(read, [p.encode() for p in PAGES]) == PAGES
    assert most == 3


def test_one_means_one_page_after_another_in_this_thread(settings) -> None:
    settings.DOCUMENT_INTAKE = {**settings.DOCUMENT_INTAKE, "OCR_PARALLEL_PAGES": 1}
    threads = set()

    def read(png: bytes) -> str:
        threads.add(threading.current_thread())
        return png.decode()

    assert sources.each_page(read, [p.encode() for p in PAGES]) == PAGES
    assert threads == {threading.current_thread()}


def test_only_a_few_rendered_pages_wait_in_memory(settings) -> None:
    settings.DOCUMENT_INTAKE = {**settings.DOCUMENT_INTAKE, "OCR_PARALLEL_PAGES": 2}
    rendered = finished = 0
    waiting = []

    def render():
        nonlocal rendered
        for page in PAGES:
            waiting.append(rendered - finished)
            rendered += 1
            yield page.encode()

    lock = threading.Lock()

    def read(png: bytes) -> str:
        nonlocal finished
        time.sleep(0.02)
        with lock:
            finished += 1
        return png.decode()

    sources.each_page(read, render())
    assert max(waiting) <= 4  # twice the readers


def test_a_page_tesseract_fails_on_fails_the_reading_as_before(settings) -> None:
    settings.DOCUMENT_INTAKE = {**settings.DOCUMENT_INTAKE, "OCR_PARALLEL_PAGES": 4}
    started = []

    def read(png: bytes) -> str:
        started.append(png)
        if png == b"Page2text":
            raise subprocess.TimeoutExpired("tesseract", 60)
        time.sleep(0.05)
        return png.decode()

    with pytest.raises(subprocess.TimeoutExpired):
        sources.each_page(read, [p.encode() for p in PAGES])
    assert len(started) < len(PAGES)  # the pages not started yet are dropped


def test_ocr_that_fails_on_a_page_is_skipped_as_before(echo_ocr, settings) -> None:
    echo_ocr(4)
    settings.DOCUMENT_INTAKE = {**settings.DOCUMENT_INTAKE, "OCR_COMMAND": "/no/such/tesseract"}
    assert sources.ocr_images([p.encode() for p in PAGES]) == ""


def test_tesseract_gets_one_thread_when_pages_run_at_once(settings, monkeypatch) -> None:
    monkeypatch.delenv("OMP_THREAD_LIMIT", raising=False)
    settings.DOCUMENT_INTAKE = {**settings.DOCUMENT_INTAKE, "OCR_PARALLEL_PAGES": 4}
    assert sources._ocr_env()["OMP_THREAD_LIMIT"] == "1"
    monkeypatch.setenv("OMP_THREAD_LIMIT", "2")  # the server's own choice stays
    assert sources._ocr_env()["OMP_THREAD_LIMIT"] == "2"
    settings.DOCUMENT_INTAKE = {**settings.DOCUMENT_INTAKE, "OCR_PARALLEL_PAGES": 1}
    assert sources._ocr_env() is None  # as before: Tesseract's own threads
