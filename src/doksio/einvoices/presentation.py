from decimal import ROUND_HALF_UP, Decimal, InvalidOperation, localcontext

from .models import InvoiceSettings


def format_amount(value, settings, *, unit=False, places=None):
    if value is None or value == "":
        return ""
    if unit:
        places = settings.decimals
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
    for row in invoice.get("lines", []):
        for field in (
            "quantity",
            "basis",
            "total",
            "tax",
            "price",
            "previous",
            "effective",
        ):
            if field in row:
                row[field] = format_amount(
                    row[field],
                    settings,
                    unit=field in ("price", "previous", "effective"),
                )
    return invoice
