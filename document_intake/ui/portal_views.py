"""Pages for the MSC portal's Scan button and the "Send to portal" (Excel) button.

``/scan?code=...`` is opened by the portal in a new tab. It asks the portal what the code is
for, signs the staff member in (no password), and redirects to a page of our own, so a
refresh never spends the code again. That page waits for the download, then opens the
document. See services/portal.py and docs/INTEGRATION.md, section 11.
"""

from __future__ import annotations

from typing import Any

from django.contrib.auth import login
from django.http import Http404, HttpRequest, HttpResponse, HttpResponseRedirect
from django.shortcuts import render
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_POST

from document_intake.exceptions import (
    IntakeError,
    PortalLinkInvalid,
    PortalUnavailable,
    UploadRejected,
)
from document_intake.models import PortalDocument, PortalDocumentState, PortalSendState
from document_intake.services import portal

from .views import (
    CONTENT_SECURITY_POLICY,
    IN_PROGRESS,
    POLL_SECONDS,
    _page_context,
    get_document,
    intake_view,
    is_allowed,
    show_message,
)

SEND_TONES: dict[str, str] = {
    PortalSendState.SENDING: "info",
    PortalSendState.SENT: "ok",
    PortalSendState.RETRYING: "warn",
    PortalSendState.FAILED: "err",
}


def _scan_message(request: HttpRequest, text: str, status: int) -> HttpResponse:
    response = render(request, "document_intake/portal_message.html", {"text": text}, status=status)
    response["Content-Security-Policy"] = CONTENT_SECURITY_POLICY
    return response


@never_cache
@require_GET
def scan(request: HttpRequest) -> HttpResponse:
    """The portal's Scan link: spend the code, sign the staff member in, go to the document."""
    if not portal.enabled():
        return _scan_message(request, "Scanning from the portal is not set up here.", 404)
    code = request.GET.get("code", "").strip()
    if not portal.valid_code(code):
        return _scan_message(
            request, "This link is not complete. Go back to the portal and click Scan again.", 400
        )
    try:
        opened = portal.open_code(code)
        portal.check_readable(opened)
    except PortalLinkInvalid as exc:
        return _scan_message(request, str(exc), 404)
    except UploadRejected as exc:
        return _scan_message(request, str(exc), 400)
    except PortalUnavailable as exc:
        return _scan_message(request, str(exc), 502)
    user = portal.staff_user(opened)
    # Someone else signed in on this browser: login() starts a new session for this person.
    login(request, user, backend="django.contrib.auth.backends.ModelBackend")
    link = portal.link_document(opened, user)
    response = HttpResponseRedirect(reverse("document_intake:portal-document", args=[link.pk]))
    response["Referrer-Policy"] = "no-referrer"  # the code stays out of other sites' logs
    return response


def _link(request: HttpRequest, pk: Any) -> PortalDocument:
    link: PortalDocument | None = portal.links_for(request.user).filter(pk=pk).first()
    if link is None:
        raise Http404("Not found.")
    return link


@intake_view
@require_GET
def portal_document(request: HttpRequest, pk: Any) -> HttpResponse:
    """Wait for the portal's document; open it once it is here."""
    link = _link(request, pk)
    document = portal.landing(link)
    if document is not None:
        return HttpResponseRedirect(reverse("document_intake:document-review", args=[document.pk]))
    context = _page_context(link=link, poll_seconds=POLL_SECONDS, failed=link.state == "failed")
    return render(request, "document_intake/portal_document.html", context)


@intake_view
@require_GET
def portal_document_status(request: HttpRequest, pk: Any) -> HttpResponse:
    """Polled by the waiting page. 204: still waiting; otherwise go to the document."""
    link = _link(request, pk)
    if portal.landing(link) is None and link.state == PortalDocumentState.WAITING:
        return HttpResponse(status=204)
    response = HttpResponse(status=204)
    response["HX-Refresh"] = "true"
    return response


@intake_view
@require_POST
def portal_document_retry(request: HttpRequest, pk: Any) -> HttpResponse:
    portal.retry_download(_link(request, pk))
    response = HttpResponse(status=204)
    response["HX-Refresh"] = "true"
    return response


# ------------------------------------------------------------------- send the Excel


def send_context(request: HttpRequest, document: Any) -> dict[str, Any] | None:
    """What the review page shows of "Send to portal"; None: no button."""
    if not portal.enabled() or portal.link_for(document) is None:
        return None
    if document.status in IN_PROGRESS or not is_allowed(request, document, review_action=True):
        return None
    send = portal.latest_send(document)
    return {
        "document": document,
        "send": send,
        "tone": SEND_TONES.get(send.state, "info") if send else "",
        "active": bool(send and send.state in (PortalSendState.SENDING, PortalSendState.RETRYING)),
        "pending_review": document.status not in ("approved", "exported", "split"),
        "split": document.status == "split" or document.split_from_id is not None,
    }


def _send_panel(request: HttpRequest, document: Any) -> HttpResponse:
    context = send_context(request, document) or {"document": document, "hidden": True}
    return render(request, "document_intake/partials/portal_send.html", context)


@intake_view
@require_POST
def portal_send(request: HttpRequest, pk: Any) -> HttpResponse:
    """Put the Excel in the outbox and start sending it."""
    document = get_document(request, pk, review_action=True)
    try:
        send, created = portal.queue_send(document, request.user)
    except IntakeError as exc:
        return show_message(request, str(exc))
    if not created:
        text = (
            "Already sent: nothing has changed since the last Excel."
            if send.state == PortalSendState.SENT
            else "This Excel is already on its way to the portal."
        )
        return show_message(request, text, "ok")
    return _send_panel(request, document)


@intake_view
@require_GET
def portal_send_status(request: HttpRequest, pk: Any) -> HttpResponse:
    """Polled while an Excel is on its way: the button with its current state."""
    return _send_panel(request, get_document(request, pk))
