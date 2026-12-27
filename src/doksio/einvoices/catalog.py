from datetime import date
from decimal import Context, Decimal, InvalidOperation, localcontext
from itertools import groupby

from django.db import transaction
from django.db.models import Exists, OuterRef, Q, Subquery

from doksio.accounts.permissions import TenantPermissions
from doksio.documents.models import Document
from doksio.documents.policies import filter_documents_for_user, has_tenant_permission

from .identifiers import key, labeled_sku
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


def allocated_nets(data):
    rows = data.get("lines", [])
    original = [number(row.get("total")) for row in rows]
    nets = original.copy()
    discounts = []
    for item in data.get("discounts", []):
        discount = dict(item, applied=False)
        discounts.append(discount)
        amount = number(item["amount"])
        rate = number(item["tax"])
        if not amount or amount < 0 or (item["tax"] and rate is None):
            continue
        indices = [
            i
            for i, row in enumerate(rows)
            if original[i]
            and original[i] > 0
            and (rate is None or rate == number(row.get("tax")))
            and (not item["category"] or row.get("category") == item["category"])
        ]
        if not item["tax"] and len({rows[i].get("tax") for i in indices}) > 1:
            continue
        base = sum(original[i] for i in indices)
        if amount > base or amount % Decimal("0.01"):
            continue
        # Largest remainder distribution keeps the header discount exact to the cent.
        shares = {i: amount * 100 * original[i] / base for i in indices}
        cents = {i: int(value) for i, value in shares.items()}
        remaining = int(amount * 100) - sum(cents.values())
        ranked = sorted(indices, key=lambda i: shares[i] - cents[i], reverse=True)
        for i in ranked[:remaining]:
            cents[i] += 1
        adjusted = {i: nets[i] - Decimal(cents[i]) / 100 for i in indices}
        if any(value < 0 for value in adjusted.values()):
            continue
        for i, value in adjusted.items():
            nets[i] = value
        discount["applied"] = True
    return nets, discounts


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
    nets, _ = allocated_nets(data)
    for ordinal, row in enumerate(data.get("lines", [])):
        sku = row.get("article", "").strip() or labeled_sku(
            row.get("name", ""), row.get("description", "")
        )
        quantity = number(row.get("quantity"))
        net = nets[ordinal]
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


def price_changed(line, reference, amount, units, count):
    if reference == line.price:
        return False
    # Each extended line amount may have been rounded by half a cent.
    tolerance = Decimal("0.005") * (units + count * line.quantity)
    return abs(line.net * units - amount * line.quantity) > tolerance


def comparison_filter(positions, visible, mode):
    if not mode:
        return positions
    # Scan only price data, one article at a time. Search filters must not
    # remove earlier purchases from the reference history.
    history = (
        visible.exclude(article_key="")
        .exclude(unit="")
        .filter(
            quantity__gt=0,
            price__gte=0,
            invoice__issued__isnull=False,
            article_key__in=positions.order_by().values("article_key"),
        )
        .exclude(invoice__number="")
        .annotate(selected=Exists(positions.filter(pk=OuterRef("pk"))))
        .values_list(
            "pk",
            "article_key",
            "unit",
            "net",
            "quantity",
            "price",
            "invoice_id",
            "invoice__currency",
            "invoice__comparable",
            "selected",
            named=True,
        )
        .order_by(
            "article_key",
            "unit",
            "invoice__currency",
            "invoice__issued",
            "invoice__document_id",
        )
    )

    def series(p):
        return p.article_key, p.unit, p.invoice__currency

    matched = []
    for _, lines in groupby(history.iterator(chunk_size=2000), series):
        reference = None
        for _, group in groupby(lines, lambda p: p.invoice_id):
            batch = list(group)
            if reference is not None:
                for p in batch:
                    if (
                        p.selected
                        and len(p.invoice__currency) == 3
                        and (mode == "missing" or price_changed(p, *reference))
                    ):
                        matched.append(p.pk)
            if batch[0].invoice__comparable:
                amount = sum(p.net for p in batch)
                units = sum(p.quantity for p in batch)
                reference = (unit_price(amount, units), amount, units, len(batch))
    if mode == "missing":
        return positions.exclude(pk__in=matched)
    return positions.filter(pk__in=matched)


def highlight_page(lines, visible):
    candidates = [
        p
        for p in lines
        if p.article_key
        and p.unit
        and p.invoice.can_compare_prices
        and p.quantity
        and p.quantity > 0
        and p.price is not None
        and p.price >= 0
    ]
    if not candidates:
        return
    # Look beyond the active page and filters, but never beyond visible invoices.
    purchases = visible.filter(invoice__comparable=True, quantity__gt=0, price__gte=0)
    earlier = purchases.filter(
        Q(invoice__issued__lt=OuterRef("invoice__issued"))
        | Q(
            invoice__issued=OuterRef("invoice__issued"),
            invoice__document_id__lt=OuterRef("invoice__document_id"),
        ),
        article_key=OuterRef("article_key"),
        unit=OuterRef("unit"),
        invoice__currency=OuterRef("invoice__currency"),
    ).order_by("-invoice__issued", "-invoice__document_id")
    prior = dict(
        Position.objects.filter(pk__in=[p.pk for p in candidates])
        .annotate(prior=Subquery(earlier.values("invoice_id")[:1]))
        .values_list("pk", "prior")
    )
    refs = {}
    for row in purchases.filter(
        invoice_id__in=set(prior.values()),
        article_key__in={p.article_key for p in candidates},
    ).values(
        "invoice_id",
        "invoice__document_id",
        "article_key",
        "unit",
        "net",
        "quantity",
        "invoice__number",
        "invoice__issued",
    ):
        ref = refs.setdefault(
            (row["invoice_id"], row["article_key"], row["unit"]),
            dict(row, amount=0, units=0, count=0),
        )
        ref["amount"] += row["net"]
        ref["units"] += row["quantity"]
        ref["count"] += 1
    for line in candidates:
        ref = refs.get((prior.get(line.pk), line.article_key, line.unit))
        if ref:
            price = unit_price(ref["amount"], ref["units"])
            line.previous = price
            line.history_position_id = line.pk
            if price_changed(line, price, ref["amount"], ref["units"], ref["count"]):
                line.previous_number = ref["invoice__number"]
                line.previous_date = ref["invoice__issued"]
                line.previous_document = ref["invoice__document_id"]
                line.increased = line.price > price
                line.percent = (line.price - price) * 100 / price if price else None


def highlight_changes(document, user, tenant, rows):
    if not has_tenant_permission(user, tenant, TenantPermissions.ARTICLES_VIEW):
        return "Für den Preisvergleich fehlt das Recht „Artikeldatenbank anzeigen“."
    invoice = (
        Invoice.objects.filter(document=document, tenant=tenant).defer("xml").first()
    )
    if not invoice:
        return "Diese Rechnung ist noch nicht in der Artikeldatenbank erfasst."
    if not invoice.can_compare_prices:
        return "Für diesen Beleg ist kein Preisvergleich möglich."
    for row in rows:
        row["unmatched"] = True
    current = list(
        invoice.position_set.select_related("invoice")
        .defer("invoice__xml")
        .exclude(article_key="")
        .exclude(unit="")
        .filter(quantity__gt=0, price__gte=0)
    )
    if not current:
        return (
            "Keine vergleichbaren Positionen mit Artikelnummer, Lieferant, "
            "Menge, Einheit und Nettobetrag."
        )
    highlight_page(current, visible_positions(user, tenant))
    compared = changed = 0
    for line in current:
        if not hasattr(line, "previous") or line.ordinal >= len(rows):
            continue
        compared += 1
        rows[line.ordinal]["unmatched"] = False
        rows[line.ordinal]["history_position_id"] = line.history_position_id
        if hasattr(line, "previous_number"):
            changed += 1
            rows[line.ordinal] = dict(
                rows[line.ordinal],
                effective=line.price,
                previous=line.previous,
                previous_number=line.previous_number,
                previous_date=line.previous_date,
                previous_document=line.previous_document,
                increased=line.increased,
                percent=line.percent,
            )
    if not compared:
        return (
            "Keine frühere sichtbare Rechnung mit passendem Artikel, "
            "Lieferanten, Einheit und Währung."
        )
    changes = "1 Preisänderung" if changed == 1 else f"{changed} Preisänderungen"
    return f"{compared} von {len(rows)} Positionen verglichen · {changes}"
