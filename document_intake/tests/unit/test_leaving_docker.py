"""Moving off Docker: the settings file, and the work that was waiting in the old queue."""

import importlib.util
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest
from django.conf import settings
from django.core.management import call_command

from document_intake.models import DocumentStatus, PortalDocument
from document_intake.tests.factories import DocumentFactory

_spec = importlib.util.spec_from_file_location(
    "docker_env", Path(settings.BASE_DIR) / "deploy" / "rocky" / "docker_env.py"
)
assert _spec
assert _spec.loader
docker_env = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(docker_env)


def containers(*env: str):
    return [
        {"Config": {"Env": list(env), "Cmd": ["celery", "worker", "--concurrency=2"]}},
        {"Config": {"Env": list(env), "Cmd": ["sh", "-c", "runserver"], "Entrypoint": None}},
    ]


def test_the_containers_settings_are_kept_and_their_addresses_changed() -> None:
    made = docker_env.settings(
        containers(
            "DJANGO_SETTINGS_MODULE=config.settings.dev",
            "DJANGO_SECRET_KEY=a=b",
            "DATABASE_URL=postgres://intake@db/intake",
            "OLLAMA_BASE_URL=http://host.docker.internal:11434",
            "INTAKE_PORTAL_API_KEY=key",
            "PATH=/bin",
        ),
        port="8008",
        rehearsal=False,
    )
    assert made["DJANGO_SETTINGS_MODULE"] == "config.settings.prod"
    assert made["DJANGO_SECRET_KEY"] == "a=b"  # so nobody is signed out
    assert "@db" not in made["DATABASE_URL"]
    assert made["OLLAMA_BASE_URL"] == "http://127.0.0.1:11434"
    assert made["CELERY_CONCURRENCY"] == "2"
    assert made["INTAKE_PORTAL_API_KEY"] == "key"
    assert "PATH" not in made


def test_a_rehearsal_cannot_reach_the_portal() -> None:
    made = docker_env.settings(
        containers(
            "INTAKE_PORTAL_API_URL=https://p.test/", "INTAKE_PORTAL_EXPORT_URL=https://p.test/"
        ),
        port="8009",
        rehearsal=True,
    )
    assert made["INTAKE_PORTAL_API_URL"] == made["INTAKE_PORTAL_EXPORT_URL"] == ""


@pytest.mark.parametrize(
    ("given", "seen"),
    [
        ("http://172.17.0.1:11434", "http://127.0.0.1:11434"),
        ("http://10.0.2.50:11434", "http://10.0.2.50:11434"),  # another server: kept
    ],
)
def test_ollamas_address(given: str, seen: str) -> None:
    assert docker_env.ollama(given) == seen


@pytest.mark.parametrize("value", ["plain-1", "", "a b", "$x `y` \\z", "it's", 'it\'s "$5" \\ `x`'])
def test_bash_reads_every_value_back(value: str) -> None:
    line = f'V={docker_env.quoted(value)}; printf %s "$V"'
    run = subprocess.run(["/bin/bash", "-c", line], capture_output=True, text=True)  # noqa: S603
    assert run.stdout == value


@pytest.mark.django_db
def test_waiting_work_is_queued_again(user) -> None:
    waiting = [DocumentFactory(uploaded_by=user, status=s) for s in ("uploaded", "processing")]
    DocumentFactory(uploaded_by=user, status=DocumentStatus.NEEDS_REVIEW)
    link = PortalDocument.objects.create(
        portal_document_id="d",
        category="Receipts",
        doc_type="receipt",
        file_type="pdf",
        size_bytes=1,
        sha256="0" * 64,
        first_opened_by=user,
    )
    with (
        patch("document_intake.tasks.extract_document.delay") as read,
        patch("document_intake.tasks.portal_download.delay") as fetched,
    ):
        call_command("requeue_pending")
    assert {call.args[0] for call in read.call_args_list} == {str(d.pk) for d in waiting}
    fetched.assert_called_once_with(str(link.pk))
