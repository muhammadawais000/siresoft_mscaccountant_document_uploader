"""Host project URLs. A portal would add the same two ``include()`` lines to its own urls."""

from django.contrib import admin
from django.contrib.auth import views as auth_views
from django.urls import include, path
from django.views.generic import RedirectView

from document_intake.ui.portal_views import scan

urlpatterns = [
    path("admin/", admin.site.urls),
    path("accounts/login/", auth_views.LoginView.as_view(), name="login"),
    path("accounts/logout/", auth_views.LogoutView.as_view(), name="logout"),
    path("api/v1/intake/", include("document_intake.api.urls")),
    path("intake/", include("document_intake.ui.urls")),
    # The MSC portal's Scan link: /scan?code=... (with or without the slash).
    path("scan", scan, name="portal-scan"),
    path("scan/", scan),
    path("", RedirectView.as_view(pattern_name="document_intake:document-list")),
]
