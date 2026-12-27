from django.db import migrations

from doksio.einvoices.identifiers import key, labeled_sku


def backfill(apps, schema_editor):
    positions = apps.get_model("einvoices", "Position").objects.using(
        schema_editor.connection.alias
    )
    after = 0
    while True:
        batch = list(
            positions.filter(pk__gt=after, sku="")
            .select_related("invoice")
            .only(
                "pk",
                "sku",
                "article_key",
                "name",
                "description",
                "invoice__supplier_key",
            )
            .order_by("pk")[:1000]
        )
        if not batch:
            break
        changed = []
        for line in batch:
            sku = labeled_sku(line.name, line.description)
            supplier = line.invoice.supplier_key
            if sku and supplier != key("name", ""):
                line.sku = sku
                line.article_key = key(supplier, sku)
                changed.append(line)
        positions.bulk_update(changed, ["sku", "article_key"])
        after = batch[-1].pk


class Migration(migrations.Migration):
    atomic = False
    dependencies = [("einvoices", "0001_initial")]
    operations = [migrations.RunPython(backfill, migrations.RunPython.noop)]
