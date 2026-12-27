"""Root URL configuration for Doksio."""

from __future__ import annotations

from django.contrib import admin
from django.http import HttpRequest, JsonResponse
from django.urls import include, path

from doksio.documents.views import index
from doksio.einvoices.views import articles, price_history, settings_invoices
from doksio.project.views import system_status, tenant_status


def health(request: HttpRequest) -> JsonResponse:
    return JsonResponse({"status": "ok"})


urlpatterns = [
    path("t/<slug:tenant_slug>/settings/einvoices/", settings_invoices, name="settings_einvoices"),
    path("t/<slug:tenant_slug>/articles/", articles, name="articles"),
    path("t/<slug:tenant_slug>/articles/<int:position_id>/history/", price_history, name="price_history"),
    path("", index, name="index"),
    path("", include("doksio.accounts.urls")),
    path("", include("doksio.alarms.urls")),
    path("s/admin/", admin.site.urls),
    path("", include("doksio.documents.urls")),
    path("", include("doksio.ingestion.urls")),
    path("", include("doksio.search.urls")),
    path("", include("doksio.workflows.urls")),
    path("", include("doksio.reports.urls")),
    path("", include("doksio.exports.urls")),
    path("", include("doksio.helpcenter.urls")),
    path("s/health/", health, name="health"),
    path("s/status/", system_status, name="system_status"),
    path("t/<slug:tenant_slug>/status/", tenant_status, name="tenant_status"),
]
