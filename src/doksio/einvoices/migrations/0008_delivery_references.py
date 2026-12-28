from django.db import migrations

from doksio.einvoices.zugferd import parse_invoice_xml


def backfill(apps, schema_editor):
    alias = schema_editor.connection.alias
    invoices = apps.get_model("einvoices", "Invoice").objects.using(alias)
    documents = apps.get_model("documents", "Document").objects.using(alias)
    after = 0
    while True:
        batch = list(
            invoices.filter(pk__gt=after)
            .select_related("document")
            .only("xml", "document__einvoice_data")
            .order_by("pk")[:50]
        )
        if not batch:
            return
        changed = []
        for invoice in batch:
            parsed = parse_invoice_xml(bytes(invoice.xml))
            if not parsed.get("delivery_references"):
                continue
            data = invoice.document.einvoice_data
            merged = dict(
                data,
                delivery_references=list(
                    dict.fromkeys(
                        data.get("delivery_references", [])
                        + parsed["delivery_references"]
                    )
                ),
            )
            if any(row.get("delivery") for row in parsed["lines"]):
                merged["lines"] = parsed["lines"]
            if merged != data:
                invoice.document.einvoice_data = merged
                changed.append(invoice.document)
        documents.bulk_update(changed, ["einvoice_data"], batch_size=50)
        after = batch[-1].pk


class Migration(migrations.Migration):
    atomic = False
    dependencies = [("einvoices", "0007_precise_prices")]
    operations = [migrations.RunPython(backfill, migrations.RunPython.noop)]
