from decimal import ROUND_HALF_UP, Decimal, InvalidOperation, localcontext

from .catalog import allocated_nets, number, unit_price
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
    nets, discounts = allocated_nets(invoice)
    invoice["discounts"] = discounts
    for discount in discounts:
        discount["amount"] = format_amount(discount["amount"], settings)
        discount["tax"] = format_amount(discount["tax"], settings)
    for row, net in zip(invoice.get("lines", []), nets, strict=True):
        row["display_unit"] = display_unit(row.get("unit", ""), settings)
        price = unit_price(net, number(row.get("quantity")))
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
    return invoice
