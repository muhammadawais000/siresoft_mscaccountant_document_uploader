# Mounting `document_intake` in another Django project

This app was built to drop into the MSC accounting portal (Django + React + Nginx +
PostgreSQL) without the portal changing this app's code, and without this app's
migrations depending on portal models.

## 1. Install

Add the app and its requirements (see `pyproject.toml`: DRF, drf-spectacular, Celery,
httpx, pdfplumber, pypdfium2, Pillow, python-magic, jsonschema). The host needs
`libmagic` installed (`apt-get install libmagic1`).

```python
INSTALLED_APPS += ["rest_framework", "drf_spectacular", "document_intake"]
```

The app uses `settings.AUTH_USER_MODEL` and never imports a concrete user model.

## 2. URLs

```python
urlpatterns += [
    path("api/v1/intake/", include("document_intake.api.urls")),  # namespace document_intake_api
    path("intake/", include("document_intake.ui.urls")),  # namespace document_intake
]
```

The prefixes can change; the UI reads its API base and page URLs from `reverse()`.
Two namespaces are used because the API and the UI are separate URL modules:
`document_intake_api:*` for the API and `document_intake:*` for pages.

If the portal has its own React frontend, mount only the API and ignore the UI. The UI
does not depend on the API: it is server-rendered with HTMX and calls the same services.

## 3. Storage

Documents use the Django storage alias in `DOCUMENT_INTAKE["STORAGE_ALIAS"]`
(default `intake_private`). It must point to storage that is **not publicly served**:

```python
STORAGES["intake_private"] = {
    "BACKEND": "document_intake.storage.PrivateFileSystemStorage",
    "OPTIONS": {"location": "/srv/intake-private"},
}
```

`PrivateFileSystemStorage` refuses to build URLs, so a mistake fails loudly. For
S3-compatible storage use a private bucket backend; files are still only served through
`GET documents/{id}/file/`.

## 4. Settings

Everything lives in one dict; only override what you need (defaults:
`document_intake/conf.py`).

```python
DOCUMENT_INTAKE = {
    "OLLAMA_BASE_URL": env("OLLAMA_BASE_URL"),
    "OLLAMA_VISION_MODEL": env("OLLAMA_VISION_MODEL"),
    "MAX_UPLOAD_BYTES": 25 * 1024 * 1024,
    "PERMISSION_CLASSES": ("portal.permissions.CanUseIntake",),
    "REVIEW_PERMISSION_CLASSES": ("portal.permissions.IsFirmStaff",),
    "DOCUMENT_SCOPE": "portal.intake.scope_documents",
}
```

Celery: the app registers one task, `document_intake.extract_document`, through
`autodiscover_tasks()`. Run at least one worker with access to the private storage.
Use `acks_late` (already set on the task) and a broker visibility timeout longer than
`OLLAMA_TIMEOUT_SECONDS`.

## 5. Linking documents to portal records

`Document` has two plain fields, not foreign keys:

| Field | Use |
|---|---|
| `owner_reference` (UUID) | The portal's client / company ID. Also scopes duplicate detection. |
| `request_reference` (text) | The portal's DocumentRequest (or period) ID. |

Send them with the upload (`owner_reference`, `request_reference` form fields) or set
them in a signal receiver. Filter the list with `?owner_reference=<uuid>`.

## 6. Permissions

Three hooks, all in `DOCUMENT_INTAKE`:

| Setting | Applies to | Default |
|---|---|---|
| `PERMISSION_CLASSES` | every API request and object | `IsOwnerOrStaff`: users see their own uploads, staff see all |
| `REVIEW_PERMISSION_CLASSES` | edit, approve, reject, clarify, duplicate, reprocess, export | module: `IsOwnerOrStaff`; this project's settings: `IsStaffReviewer` |
| `DOCUMENT_SCOPE` | which documents a user can list or open (`(user, queryset) -> queryset`) | own uploads; staff all |

The spec says clients upload but never approve accounting entries. This project's
settings therefore use `document_intake.api.permissions.IsStaffReviewer` (only
`is_staff` users review); copy that line into the portal's `DOCUMENT_INTAKE`, or use the
portal's own staff class. A client then still uploads, sees the list and opens the review
page read-only: the review page hides every edit and action control, and the endpoints
answer 403. Make `DOCUMENT_SCOPE` follow client assignments (for example: client users
see their company's documents; staff see their assigned clients). Documents outside the
scope return 404, not 403.

## 7. Signals

Subscribe without modifying this app. Both fire after the transaction commits.

```python
from document_intake.signals import document_approved, document_extracted


@receiver(document_extracted)
def notify_accountant(sender, document, result, **kwargs): ...


@receiver(document_approved)
def mark_request_received(sender, document, result, actor, **kwargs): ...
```

## 8. Swapping the extraction engine

Implement `document_intake.providers.base.ExtractionProvider` (`complete_json`,
`model_for`) and set `DOCUMENT_INTAKE["PROVIDER_CLASS"]`. Business logic, validation and
the UI do not change.

## 9. Templates

UI templates extend `document_intake/base.html`. To use the portal's shell, override that
template in the portal's template directory and keep the `head`, `page_title`, `actions`,
`content` and `scripts` blocks, the `htmx-config` meta tag, the `hx-headers` CSRF attribute
on `<body>`, the `#messages` element and the `vendor/htmx.min.js` script.

## 10. Excel, JSON and "Send to portal"

The review page has **Download Excel** and an **Export** menu (**Download JSON**, and
**Send to portal (JSON)** when an address is set). They work at any status once a
document has data; nothing needs to be approved first. Only reviewers (the review
permission classes) see and use them.

| | UI | API |
|---|---|---|
| Excel | `documents/<id>/export.xlsx` | `GET .../documents/<id>/export.xlsx` |
| JSON | `documents/<id>/export.json` | `GET .../documents/<id>/export.json` |
| Send to portal | `POST documents/<id>/send-to-portal/` | `POST .../documents/<id>/send-to-portal/` |

- **Excel** sheets: *Transactions* (statements) or *Line items* (receipts and invoices)
  first, so the file opens on them; then *Summary* (document and every field), *Journal*
  (the common records), *Issues*. Amounts
  are numbers, dates are dates; no formulas are written. Changes no status.
- **JSON** (`"schema": "msc-intake-export/1"`): `document` (id, filename, document_type,
  status, `review_status` "approved" or "pending", company_name, owner_reference,
  request_reference, split_from, source_pages, page_count, version, extraction_method,
  model), `fields` (key, label, value, as_printed, status), `lines` (line, page, date,
  posting_date, description, debit, credit, amount, balance, tax, pre_tax, quantity,
  unit_price, transaction_number, card_last4, excluded_by_operator, status), `records`
  (section 10 common records), `issues`. Amounts are strings with two decimals.
- **Send to portal** POSTs that JSON to `INTAKE_PORTAL_EXPORT_URL` with
  `Authorization: Bearer <INTAKE_PORTAL_EXPORT_TOKEN>` and
  `Idempotency-Key: <document id>:<version>` (the same for a resend of the same version).
  Any 2xx answer counts as received. Otherwise the reviewer sees "The portal did not accept
  the data (HTTP nnn)" or "could not be reached"; the portal's answer is never shown or
  logged. The send is audited (`export`, format `portal`).
- An approved document becomes **Exported** when its JSON is downloaded or sent, as with
  the CSV; a pending one keeps its status.

## Credit card statements in the result response

For `credit_card_statement` results the API adds these keys; every older key keeps its
meaning (`lines[].amount` is still credit minus debit). Results extracted before this
format have none of them until the document is reprocessed.

| Key | Meaning |
|---|---|
| `status` | `ok`, or `needs_review` when a check fails, cannot run, or a row reads like a payment but is printed as a charge |
| `debits`, `credits` | rows split by the printed sign only; `amount` is positive in both |
| `unclassified` | rows without an amount |
| `totals` | `total_pretax`, `total_tax` (null without a tax column), `total_debits`, `total_credits` |
| `balance` | `previous` - `total_credits` + `total_debits` = `calculated_closing`, next to `printed_closing` |
| `checks` | `closing_ok`, `debits_ok`, `credits_ok`, `rows_ok`, `section_ok`: true, false, or null (not printed or not checkable) |
| `check_details`, `warnings` | what was compared and why a check failed |

A failed check is an error issue, so approval needs `acknowledge_errors`. Amounts are
decimal strings. `rows_ok` counts rows in the PDF text (BMO, TD and CIBC layouts); scans and
other layouts give null.
