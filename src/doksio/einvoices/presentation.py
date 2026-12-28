from datetime import date
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation, localcontext

from .catalog import invoice_prices, number
from .models import InvoiceSettings
from .units import display_unit

DOCUMENT_TYPES = {
    "380": "Rechnung",
    "381": "Gutschrift",
    "384": "Rechnungskorrektur",
    "261": "Gutschrift (Selbstabrechnung)",
    "84": "Belastungsanzeige",
    "383": "Belastungsanzeige",
    "386": "Vorausrechnung",
    "389": "Selbstabrechnung",
}
PAYMENT_TYPES = {
    "1": "Nicht festgelegt",
    "10": "Barzahlung",
    "20": "Scheck",
    "30": "Überweisung",
    "42": "Zahlung auf Bankkonto",
    "48": "Kartenzahlung",
    "49": "Lastschrift",
    "57": "Nach Vereinbarung",
    "58": "SEPA-Überweisung",
    "59": "SEPA-Lastschrift",
    "97": "Verrechnung",
    "ZZZ": "Vereinbart",
}


def display_date(value):
    try:
        return date.fromisoformat(value).strftime("%d.%m.%Y")
    except ValueError:
        return value


def _period_label(period):
    start = display_date(period.get("start", ""))
    end = display_date(period.get("end", ""))
    if start and end:
        return start if start == end else f"{start} bis {end}"
    return f"ab {start}" if start else f"bis {end}" if end else ""


def _valid_gtin(value):
    if len(value) not in (8, 12, 13, 14) or not value.isascii() or not value.isdigit():
        return False
    weighted = sum(
        int(digit) * (3 if i % 2 else 1) for i, digit in enumerate(reversed(value))
    )
    return weighted % 10 == 0


def _additional_details(invoice, settings):
    code = invoice.get("type_code") or "380"
    invoice["kind"] = DOCUMENT_TYPES.get(code, f"Beleg (Typ {code})")
    invoice["is_credit"] = code in ("381", "261")
    invoice["payment_methods"] = list(
        dict.fromkeys(
            PAYMENT_TYPES.get(value, f"Zahlungsart {value}")
            for value in invoice.get("payment_codes", [])
        )
    )
    invoice["period_label"] = _period_label(invoice.get("period", {}))
    shipping = invoice.get("shipping", {}).copy()
    shipping["date"] = display_date(shipping.get("date", ""))
    if shipping.get("address") == invoice.get("buyer_address"):
        shipping.pop("address", None)
    if shipping.get("name") == invoice.get("buyer_name") and not shipping.get(
        "address"
    ):
        shipping.pop("name", None)
    invoice["shipping"] = shipping
    invoice["terms"] = []
    for term in invoice.get("payment_terms", []):
        desc = display_date(term.get("description", ""))
        due = display_date(term.get("due", ""))
        invoice["terms"].append(
            {
                "description": desc if desc != due else "",
                "due": due,
                "discount": format_amount(term.get("discount"), settings)
                if number(term.get("discount"))
                else "",
                "discount_days": term.get("discount_days", ""),
                "discount_date": display_date(term.get("discount_date", "")),
            }
        )
    total = number(invoice.get("charge_total"))
    if total is None and invoice.get("charges"):
        amounts = [number(item.get("amount")) for item in invoice["charges"]]
        if None not in amounts:
            total = sum(amounts)
    invoice["charge_total"] = (
        format_amount(invoice.get("charge_total") or total, settings) if total else ""
    )
    invoice["charges"] = [
        _adjustment_label(a, settings) for a in invoice.get("charges", [])
    ]


def _adjustment_label(item, settings):
    return {
        **item,
        "is_charge": item.get("charge") in ("true", "1"),
        **{
            key: format_amount(item.get(key), settings)
            for key in ("amount", "percent", "base", "tax")
        },
    }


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
    for reference, group in groups.items():
        stamp = next(
            (r["delivery"]["date"] for r in group if r.get("delivery", {}).get("date")),
            "",
        )
        try:
            issued = date.fromisoformat(stamp)
        except ValueError:
            issued = None
        group[0]["delivery_heading"] = {"number": reference, "date": issued}
        invoice["lines"].extend(group)
    for ref in invoice.get("delivery_references", []):
        if ref.isdecimal() and ref not in groups:
            variants = [
                n for n in groups if n.isdecimal() and n.lstrip("0") == ref.lstrip("0")
            ]
            if len(variants) == 1:
                groups[variants[0]][0]["delivery_heading"].setdefault(
                    "aliases", []
                ).append(ref)
    grouped = {
        alias
        for rows in groups.values()
        for alias in rows[0]["delivery_heading"].get("aliases", [])
    }
    invoice["delivery_references"] = [
        ref
        for ref in invoice.get("delivery_references", [])
        if ref not in groups and ref not in grouped
    ]


def present_invoice(invoice, tenant):
    settings = (
        InvoiceSettings.objects.filter(tenant=tenant).first() or InvoiceSettings()
    )
    _additional_details(invoice, settings)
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
        row["period_label"] = _period_label(row.get("period", {}))
        if row.get("gtin"):
            row["invalid_gtin"] = not _valid_gtin(row["gtin"])
        row["delivery_date"] = display_date(row.get("delivery_date", ""))
        row["price_details"] = [
            _adjustment_label(item, settings)
            for item in row.get("price_adjustments", [])
            if number(item.get("amount"))
        ]
        row["list_price"] = format_price(row.get("list_price"), settings)
        row["adjustment_details"] = [
            _adjustment_label(item, settings) for item in row.get("adjustments", [])
        ]
        if (
            row["price_details"]
            or row.get("adjustments")
            or number(row.get("basis")) not in (None, Decimal(1))
        ):
            row["source_price"] = format_price(row.get("price"), settings)
            row["source_basis"] = format_amount(row.get("basis") or "1", settings)
            row["source_total"] = format_amount(row.get("total"), settings)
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
