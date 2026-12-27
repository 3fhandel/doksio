from django.db import migrations


def grant(apps, schema_editor):
    permission, _ = apps.get_model(
        "accounts", "TenantPermission"
    ).objects.update_or_create(
        code="articles.view",
        defaults=dict(
            label="Artikeldatenbank anzeigen",
            category="Auswertungen",
            description="Artikel und frühere Einkaufspreise aus sichtbaren E-Rechnungen ansehen.",
            sort_order=86,
        ),
    )
    for role in apps.get_model("accounts", "TenantRole").objects.filter(
        slug="admin", is_system_role=True
    ):
        role.permissions.add(permission)


def revoke(apps, schema_editor):
    apps.get_model("accounts", "TenantPermission").objects.filter(
        code="articles.view"
    ).delete()


class Migration(migrations.Migration):
    dependencies = [("accounts", "0025_weekly_summary")]
    operations = [migrations.RunPython(grant, revoke)]
