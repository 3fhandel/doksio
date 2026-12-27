from django.db import migrations

from doksio.einvoices.catalog import allocated_nets, unit_price
from doksio.einvoices.zugferd import parse_invoice_xml


def recalculate(apps, schema_editor):
    alias = schema_editor.connection.alias
    invoices = apps.get_model("einvoices", "Invoice").objects.using(alias)
    positions = apps.get_model("einvoices", "Position").objects.using(alias)
    for invoice in invoices.only("pk", "xml").order_by("pk").iterator(chunk_size=50):
        xml = bytes(invoice.xml)
        if b"AllowanceCharge" not in xml and b"\x00" not in xml:
            continue
        data = parse_invoice_xml(xml)
        if not data.get("discounts"):
            continue
        nets, _ = allocated_nets(data)
        changed = []
        for line in positions.filter(invoice_id=invoice.pk):
            if line.ordinal < len(nets) and line.net != nets[line.ordinal]:
                line.net = nets[line.ordinal]
                line.price = unit_price(line.net, line.quantity)
                changed.append(line)
        positions.bulk_update(changed, ["net", "price"], batch_size=500)


class Migration(migrations.Migration):
    atomic = False
    dependencies = [("einvoices", "0003_invoicesettings")]
    operations = [migrations.RunPython(recalculate, migrations.RunPython.noop)]
