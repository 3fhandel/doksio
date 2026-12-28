from django.db import migrations

from doksio.einvoices.catalog import invoice_prices, number
from doksio.einvoices.zugferd import parse_invoice_xml


def recalculate(apps, schema_editor):
    alias = schema_editor.connection.alias
    invoices = apps.get_model("einvoices", "Invoice").objects.using(alias)
    positions = apps.get_model("einvoices", "Position").objects.using(alias)
    after = 0
    while True:
        batch = list(invoices.filter(pk__gt=after).order_by("pk").only("xml")[:50])
        if not batch:
            return
        by_invoice = {}
        for invoice in batch:
            data = parse_invoice_xml(bytes(invoice.xml))
            if data.get("lines"):
                nets, prices, _ = invoice_prices(data)
                by_invoice[invoice.pk] = list(
                    zip(data["lines"], nets, prices, strict=True)
                )
        changed = []
        for line in positions.filter(invoice_id__in=by_invoice).only(
            "invoice_id", "ordinal", "quantity", "net", "price", "unit"
        ):
            rows = by_invoice[line.invoice_id]
            if line.ordinal >= len(rows):
                continue
            row, net, price = rows[line.ordinal]
            if (
                price is not None
                and price != line.price
                and net == line.net
                and number(row.get("quantity")) == line.quantity
                and row.get("unit", "").strip().upper() == line.unit
            ):
                line.price = price
                changed.append(line)
        positions.bulk_update(changed, ["price"], batch_size=500)
        after = batch[-1].pk


class Migration(migrations.Migration):
    atomic = False
    dependencies = [("einvoices", "0006_invoicesettings_unit_format")]
    operations = [migrations.RunPython(recalculate, migrations.RunPython.noop)]
