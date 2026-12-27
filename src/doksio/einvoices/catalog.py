from datetime import date
from decimal import Context, Decimal, InvalidOperation, localcontext
from hashlib import sha256

from django.db import transaction
from django.db.models import F, Q, Window
from django.db.models.functions import DenseRank

from doksio.accounts.permissions import TenantPermissions
from doksio.documents.models import Document
from doksio.documents.policies import filter_documents_for_user, has_tenant_permission

from .models import Invoice, Position

DECIMAL_CONTEXT = Context(prec=32)


def number(value):
    try:
        result = Decimal(str(value))
        if result.is_finite() and result.copy_abs() < Decimal("1e20"):
            rounded = result.quantize(Decimal("1e-10"), context=DECIMAL_CONTEXT.copy())
            if rounded.copy_abs() < Decimal("1e20"):
                return rounded
    except InvalidOperation:
        pass
    return None


def unit_price(net, quantity):
    if net is None or not quantity:
        return None
    with localcontext() as ctx:
        ctx.prec = 48
        return (net / quantity).quantize(Decimal("1e-8"))


def key(*parts):
    return sha256("\0".join(parts).encode()).hexdigest()


@transaction.atomic
def index_invoice(document, extracted):
    data = extracted.data
    try:
        issued = date.fromisoformat(data.get("invoice_date", ""))
    except ValueError:
        issued = None
    supplier = data.get("seller_name", "").strip()
    tax_id = data.get("seller_tax_id", "").strip().upper()
    identity = (
        key("tax", tax_id)
        if tax_id
        else key("name", " ".join(supplier.casefold().split()))
    )
    currency = data.get("currency", "").strip().upper()
    invoice, created = Invoice.objects.get_or_create(
        document=document,
        defaults=dict(
            tenant_id=document.tenant_id,
            xml=extracted.xml_bytes or extracted.raw_xml.encode(),
            number=data.get("invoice_number", ""),
            issued=issued,
            supplier=supplier,
            supplier_key=identity,
            currency=currency[:8],
            comparable=bool(
                issued
                and len(currency) == 3
                and data.get("invoice_number")
                and data.get("type_code", "") not in {"381", "384", "261"}
            ),
        ),
    )
    if not created:
        return invoice
    positions = []
    for ordinal, row in enumerate(data.get("lines", [])):
        sku = row.get("article", "").strip()
        quantity = number(row.get("quantity"))
        net = number(row.get("total"))
        positions.append(
            Position(
                invoice=invoice,
                ordinal=ordinal,
                sku=sku,
                article_key=key(identity, sku) if sku and (supplier or tax_id) else "",
                name=row.get("name", ""),
                description=row.get("description", ""),
                unit=row.get("unit", "").strip().upper(),
                quantity=quantity,
                net=net,
                price=unit_price(net, quantity),
                tax=number(row.get("tax")),
            )
        )
    Position.objects.bulk_create(positions, batch_size=500)
    return invoice


def visible_positions(user, tenant):
    if not has_tenant_permission(user, tenant, TenantPermissions.ARTICLES_VIEW):
        return Position.objects.none()
    documents = filter_documents_for_user(
        Document.objects.filter(tenant=tenant), user, tenant
    )
    return Position.objects.filter(
        invoice__tenant=tenant, invoice__document__in=documents
    )


def highlight_changes(document, user, tenant, rows):
    invoice = (
        Invoice.objects.filter(document=document, tenant=tenant, comparable=True)
        .defer("xml")
        .first()
    )
    if not invoice:
        return
    current = list(
        invoice.position_set.exclude(article_key="")
        .exclude(unit="")
        .filter(quantity__gt=0, price__gte=0)
    )
    if not current:
        return
    # Rank invoices, not positions. Keep all lines of the last comparable purchase.
    previous = (
        visible_positions(user, tenant)
        .filter(
            Q(invoice__issued__lt=invoice.issued)
            | Q(invoice__issued=invoice.issued, invoice__document_id__lt=document.pk),
            invoice__supplier_key=invoice.supplier_key,
            invoice__currency=invoice.currency,
            invoice__comparable=True,
            article_key__in={p.article_key for p in current},
            quantity__gt=0,
            price__gte=0,
        )
        .values(
            "article_key",
            "unit",
            "invoice__number",
            "invoice__issued",
            "net",
            "quantity",
        )
        .annotate(
            rank=Window(
                DenseRank(),
                partition_by=[F("article_key"), F("unit")],
                order_by=[
                    F("invoice__issued").desc(),
                    F("invoice__document_id").desc(),
                ],
            )
        )
        .filter(rank=1)
    )
    references = {}
    for p in previous:
        ref = references.setdefault(
            (p["article_key"], p["unit"]), dict(p, amount=0, units=0)
        )
        ref["amount"] += p["net"]
        ref["units"] += p["quantity"]
    for line in current:
        ref = references.get((line.article_key, line.unit))
        if not ref or line.ordinal >= len(rows):
            continue
        price = unit_price(ref["amount"], ref["units"])
        if price != line.price:
            rows[line.ordinal] = dict(
                rows[line.ordinal],
                effective=line.price,
                previous=price,
                previous_number=ref["invoice__number"],
                previous_date=ref["invoice__issued"],
            )
