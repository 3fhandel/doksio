from django import forms
from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db.models import F, Q
from django.shortcuts import redirect, render

from doksio.accounts.permissions import TenantPermissions
from doksio.documents.policies import can_manage_document_spaces, has_tenant_permission
from doksio.tenancy.services import get_tenant_for_user

from .catalog import highlight_page, visible_positions
from .models import InvoiceSettings
from .presentation import format_amount


class InvoiceSettingsForm(forms.ModelForm):
    class Meta:
        model = InvoiceSettings
        fields = ["amount_format", "decimals"]
        widgets = {
            "amount_format": forms.Select(attrs={"class": "form-select"}),
            "decimals": forms.Select(attrs={"class": "form-select"}),
        }


def settings_invoices(request, tenant_slug):
    tenant = get_tenant_for_user(request.user, tenant_slug)
    if not tenant or not can_manage_document_spaces(request.user, tenant):
        raise PermissionDenied
    settings = InvoiceSettings.objects.filter(tenant=tenant).first()
    form = InvoiceSettingsForm(
        request.POST if request.method == "POST" else None,
        instance=settings or InvoiceSettings(tenant=tenant),
    )
    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, "Einstellungen für eRechnungen gespeichert.")
        return redirect("settings_einvoices", tenant_slug=tenant.slug)
    return render(
        request,
        "documents/settings_einvoices.html",
        {
            "tenant": tenant,
            "form": form,
            "active_settings_section": "einvoices",
        },
    )


def date_field(label):
    return forms.DateField(
        label=label,
        required=False,
        input_formats=["%d.%m.%Y", "%Y-%m-%d"],
        widget=forms.DateInput(
            format="%d.%m.%Y",
            attrs={"placeholder": "TT.MM.JJJJ", "data-smart-date": "true"},
        ),
    )


class ArticleSearch(forms.Form):
    q = forms.CharField(label="Artikel oder Artikelnummer", required=False)
    supplier = forms.CharField(label="Lieferant", required=False)
    number = forms.CharField(label="Rechnungsnummer", required=False)
    start = date_field("Rechnung vom")
    end = date_field("Bis")
    minimum = forms.DecimalField(
        label="Netto je Einheit ab",
        required=False,
        localize=True,
        max_digits=38,
        decimal_places=8,
    )
    maximum = forms.DecimalField(
        label="Bis Preis",
        required=False,
        localize=True,
        max_digits=38,
        decimal_places=8,
    )
    unit = forms.CharField(label="Einheit", required=False)
    currency = forms.CharField(label="Währung", required=False)
    sku = forms.CharField(label="Exakte Artikelnummer", required=False)
    order = forms.ChoiceField(
        label="Sortierung",
        required=False,
        choices=[
            ("", "Neueste Rechnung zuerst"),
            ("old", "Älteste Rechnung zuerst"),
            ("low", "Preis aufsteigend"),
            ("high", "Preis absteigend"),
        ],
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field in self.fields.values():
            field.widget.attrs["class"] = (
                "form-select"
                if isinstance(field, forms.ChoiceField)
                else "form-control"
            )

    def apply(self, positions):
        if not self.is_valid():
            return positions.none()
        data = self.cleaned_data
        if term := data["q"]:
            positions = positions.filter(
                Q(name__icontains=term)
                | Q(description__icontains=term)
                | Q(sku__icontains=term)
            )
        for field, lookup in {
            "supplier": "invoice__supplier__icontains",
            "number": "invoice__number__icontains",
            "start": "invoice__issued__gte",
            "end": "invoice__issued__lte",
            "minimum": "price__gte",
            "maximum": "price__lte",
            "unit": "unit__iexact",
            "currency": "invoice__currency__iexact",
            "sku": "sku",
        }.items():
            if data[field] not in ("", None):
                positions = positions.filter(**{lookup: data[field]})
        sort = {
            "old": F("invoice__issued").asc(nulls_last=True),
            "low": F("price").asc(nulls_last=True),
            "high": F("price").desc(nulls_last=True),
        }
        return positions.order_by(
            sort.get(data["order"], F("invoice__issued").desc(nulls_last=True)),
            "-invoice__document_id",
            "ordinal",
        )


def articles(request, tenant_slug):
    tenant = get_tenant_for_user(request.user, tenant_slug)
    if not tenant or not has_tenant_permission(
        request.user, tenant, TenantPermissions.ARTICLES_VIEW
    ):
        raise PermissionDenied
    positions = (
        visible_positions(request.user, tenant)
        .select_related("invoice")
        .defer("invoice__xml")
    )
    history = request.GET.get("article")
    if history:
        positions = positions.filter(article_key=history)
    form = ArticleSearch(request.GET)
    page = Paginator(form.apply(positions), 40).get_page(request.GET.get("page"))
    highlight_page(page.object_list, positions)
    settings = (
        InvoiceSettings.objects.filter(tenant=tenant).first() or InvoiceSettings()
    )
    for line in page.object_list:
        line.display_price = format_amount(line.price, settings, unit=True)
        line.display_net = format_amount(line.net, settings, places=2)
        if hasattr(line, "previous_number"):
            line.display_previous = format_amount(line.previous, settings, unit=True)
    return render(
        request,
        "articles.html",
        {"tenant": tenant, "form": form, "page": page, "history": history},
    )
