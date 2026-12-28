from calendar import monthrange
from datetime import date
from itertools import batched

from django import forms
from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db.models import F, Q, Sum
from django.shortcuts import get_object_or_404, redirect, render

from doksio.accounts.permissions import TenantPermissions
from doksio.documents.policies import can_manage_document_spaces, has_tenant_permission
from doksio.tenancy.services import get_tenant_for_user

from .catalog import comparison_filter, highlight_page, unit_price, visible_positions
from .models import InvoiceSettings
from .presentation import format_amount, format_price
from .units import display_unit, matching_codes


class InvoiceSettingsForm(forms.ModelForm):
    class Meta:
        model = InvoiceSettings
        fields = ["amount_format", "decimals", "unit_format"]
        widgets = {
            "amount_format": forms.Select(attrs={"class": "form-select"}),
            "decimals": forms.Select(attrs={"class": "form-select"}),
            "unit_format": forms.Select(attrs={"class": "form-select"}),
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


class HistoryRange(forms.Form):
    start = date_field("Von")
    end = date_field("Bis")

    def clean(self):
        data = super().clean()
        if not data.get("start") or not data.get("end"):
            raise forms.ValidationError("Bitte beide Datumsfelder ausfüllen.")
        if data["start"] > data["end"]:
            raise forms.ValidationError("Das Startdatum liegt nach dem Enddatum.")
        return data


def price_history(request, tenant_slug, position_id):
    tenant = get_tenant_for_user(request.user, tenant_slug)
    if not tenant or not has_tenant_permission(
        request.user, tenant, TenantPermissions.ARTICLES_VIEW
    ):
        raise PermissionDenied
    visible = visible_positions(request.user, tenant)
    line = get_object_or_404(
        visible.exclude(article_key="")
        .exclude(unit="")
        .select_related("invoice")
        .defer("invoice__xml"),
        pk=position_id,
        invoice__issued__isnull=False,
    )
    end = line.invoice.issued
    year = max(1, end.year - 1)
    start = date(year, end.month, min(end.day, monthrange(year, end.month)[1]))
    form = HistoryRange(
        request.GET or None, initial={"start": start, "end": end}, auto_id="history_%s"
    )
    for field in form.fields.values():
        field.widget.attrs["class"] = "form-control form-control-sm"
    settings = InvoiceSettings.objects.filter(tenant=tenant).first() or InvoiceSettings()
    line.display_unit = display_unit(line.unit, settings)
    context = {"form": form, "line": line, "tenant": tenant}
    if form.is_bound:
        if not form.is_valid():
            return render(request, "includes/price_history.html", context)
        start, end = form.cleaned_data["start"], form.cleaned_data["end"]
    purchases = (
        visible.filter(
            article_key=line.article_key,
            unit=line.unit,
            invoice__currency=line.invoice.currency,
            invoice__comparable=True,
            invoice__issued__range=(start, end),
            quantity__gt=0,
            price__gte=0,
        )
        .values("invoice__issued", "invoice__document_id", "invoice__number")
        .annotate(amount=Sum(F("price") * F("quantity")), units=Sum("quantity"))
        .order_by("invoice__issued", "invoice__document_id")
    )
    points = list(purchases)
    if points:
        prices = [unit_price(p["amount"], p["units"]) for p in points]
        low, high = min(prices), max(prices)
        for p, price in zip(points, prices, strict=True):
            p["price"] = format_price(price, settings)
            p["display_units"] = format_amount(p["units"], settings)
            p["x"] = (
                round(1000 * (p["invoice__issued"] - start).days / (end - start).days)
                if end > start
                else 500
            )
            p["y"] = (
                100 if low == high else 190 - round(180 * (price - low) / (high - low))
            )
        path = [f"M{points[0]['x']} {points[0]['y']}"]
        path.extend(f"L{p['x']} {p['y']}" for p in points[1:])
        context.update(
            price_path=" ".join(path),
            points=points,
            start=start,
            end=end,
            low=format_price(low, settings),
            high=format_price(high, settings),
        )
    return render(request, "includes/price_history.html", context)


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
    development = forms.ChoiceField(
        label="Preisentwicklung",
        required=False,
        choices=[
            ("", "Alle Artikel"),
            ("changed", "Nur Änderungen"),
            ("missing", "Nur ohne Entwicklung"),
        ],
    )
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
        if unit := data["unit"]:
            positions = positions.filter(
                Q(unit__iexact=unit) | Q(unit__in=matching_codes(unit))
            )
        for field, lookup in {
            "supplier": "invoice__supplier__icontains",
            "number": "invoice__number__icontains",
            "start": "invoice__issued__gte",
            "end": "invoice__issued__lte",
            "minimum": "price__gte",
            "maximum": "price__lte",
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
    results = form.apply(positions)
    results = comparison_filter(
        results,
        positions,
        form.cleaned_data.get("development") if not form.errors else "",
    )
    page = Paginator(results, 40).get_page(request.GET.get("page"))
    settings = (
        InvoiceSettings.objects.filter(tenant=tenant).first() or InvoiceSettings()
    )

    def printable_rows():
        for batch in batched(results.iterator(chunk_size=500), 500):
            yield from display_rows(batch, positions, settings)

    if request.GET.get("print") in ("page", "all"):
        all_rows = request.GET["print"] == "all"
        return render(
            request,
            "articles_print.html",
            {
                "tenant": tenant,
                "rows": printable_rows()
                if all_rows
                else display_rows(page.object_list, positions, settings),
                "count": page.paginator.count if all_rows else len(page),
                "filters": [
                    (
                        field.label,
                        dict(field.field.choices)[field.value()]
                        if isinstance(field.field, forms.ChoiceField)
                        else field.value(),
                    )
                    for field in form
                    if field.value() and not form.errors
                ],
            },
        )
    page.object_list = list(display_rows(page.object_list, positions, settings))
    return render(
        request,
        "articles.html",
        {"tenant": tenant, "form": form, "page": page, "history": history},
    )


def display_rows(lines, positions, settings):
    highlight_page(lines, positions)
    for line in lines:
        line.display_price = format_price(line.price, settings)
        line.display_unit = display_unit(line.unit, settings)
        line.display_quantity = format_amount(line.quantity, settings)
        line.display_net = format_amount(line.net, settings, places=2)
        if hasattr(line, "previous_number"):
            line.display_previous = format_price(line.previous, settings)
            line.display_percent = format_amount(line.percent, settings, places=2)
        yield line
