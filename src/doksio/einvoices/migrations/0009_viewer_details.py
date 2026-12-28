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
            doc = invoice.document
            data = doc.einvoice_data
            parsed = parse_invoice_xml(bytes(invoice.xml))
            if not parsed or (data.get("lines") and not parsed.get("lines")):
                continue
            # Keep source metadata and the original position order used by review marks.
            if data.get("lines") and (
                len(data["lines"]) != len(parsed["lines"])
                or any(
                    old.get("position") and old["position"] != new.get("position")
                    for old, new in zip(data["lines"], parsed["lines"], strict=True)
                )
            ):
                continue
            merged = {**data, **parsed}
            if merged != data:
                doc.einvoice_data = merged
                changed.append(doc)
        documents.bulk_update(changed, ["einvoice_data"], batch_size=50)
        after = batch[-1].pk


class Migration(migrations.Migration):
    atomic = False
    dependencies = [("einvoices", "0008_delivery_references")]
    operations = [migrations.RunPython(backfill, migrations.RunPython.noop)]
