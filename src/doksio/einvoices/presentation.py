from datetime import date
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation, localcontext

from .catalog import invoice_prices, number
from .models import InvoiceSettings
from .units import display_unit


def format_price(value, settings):
    return format_amount(value, settings, places=settings.decimals)


def format_amount(value, settings, *, places=None):
    if value is None or value == "":
        return ""
    german = settings.amount_format == "de"
    if isinstance(value, str) and places is None and not german:
        return value
    try:
        amount = Decimal(value)
        if not amount.is_finite() or abs(amount.adjusted()) > 100:
            return str(value)
        with localcontext() as ctx:
            ctx.rounding = ROUND_HALF_UP
            spec = "," if german else ""
            if places is not None:
                spec += f".{places}"
            result = format(amount, spec + "f")
            if places is None and isinstance(value, Decimal) and "." in result:
                result = result.rstrip("0").rstrip(".")
            return result.translate(str.maketrans(".,", ",.")) if german else result
    except InvalidOperation:
        return str(value)


def group_deliveries(invoice):
    rows = invoice.get("lines", [])
    if not any(row.get("delivery") for row in rows):
        return
    groups = {}
    for index, row in enumerate(rows, 1):
        row.setdefault("position", str(index))
        delivery = row.get("delivery", {})
        groups.setdefault(delivery.get("number", ""), []).append(row)
    invoice["lines"] = []
    for number, group in groups.items():
        stamp = next(
            (r["delivery"]["date"] for r in group if r.get("delivery", {}).get("date")),
            "",
        )
        try:
            issued = date.fromisoformat(stamp)
        except ValueError:
            issued = None
        group[0]["delivery_heading"] = {"number": number, "date": issued}
        invoice["lines"].extend(group)
    invoice["delivery_references"] = [
        ref for ref in invoice.get("delivery_references", []) if ref not in groups
    ]


def present_invoice(invoice, tenant):
    settings = (
        InvoiceSettings.objects.filter(tenant=tenant).first() or InvoiceSettings()
    )
    for field in (
        "tax_basis_total_amount",
        "tax_total_amount",
        "grand_total_amount",
        "due_payable_amount",
    ):
        invoice[field] = format_amount(invoice.get(field), settings)
    for row in invoice["tax_breakdown"]:
        for field in ("rate", "net_amount", "tax_amount", "gross_amount"):
            row[field] = format_amount(row.get(field), settings)
    nets, prices, discounts = invoice_prices(invoice)
    invoice["discounts"] = discounts
    for discount in discounts:
        discount["amount"] = format_amount(discount["amount"], settings)
        discount["tax"] = format_amount(discount["tax"], settings)
    for row, net, price in zip(invoice.get("lines", []), nets, prices, strict=True):
        row["display_unit"] = display_unit(row.get("unit", ""), settings)
        price = row.get("indexed_price", price)
        if price is not None:
            row["price"] = price
            row.pop("basis", None)
        if net != number(row.get("total")):
            row["total"] = format(net, ".2f")
        for field in ("price", "previous", "effective"):
            if field in row:
                row[field] = format_price(row[field], settings)
        if row.get("percent") is not None:
            row["display_percent"] = format_amount(row["percent"], settings, places=2)
        for field in (
            "quantity",
            "basis",
            "total",
            "tax",
        ):
            if field in row:
                row[field] = format_amount(row[field], settings)
    group_deliveries(invoice)
    return invoice
