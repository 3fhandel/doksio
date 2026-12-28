from django.db import models


class InvoiceSettings(models.Model):
    unit_format = models.CharField(
        "Mengeneinheiten",
        max_length=12,
        default="short",
        choices=[
            ("original", "Originalcode"),
            ("short", "Deutsche Kurzform"),
            ("long", "Deutsche Langform"),
        ],
    )
    tenant = models.OneToOneField("tenancy.Tenant", on_delete=models.CASCADE)
    amount_format = models.CharField(
        "Beträge darstellen",
        max_length=12,
        default="original",
        choices=[("original", "Unverändert übernehmen"), ("de", "Deutsch (1.234,56)")],
    )
    decimals = models.PositiveSmallIntegerField(
        "Rundung der Einzelpreise",
        blank=True,
        null=True,
        choices=[(None, "Nicht runden"), (1, "1 Dezimalstelle")]
        + [(n, f"{n} Dezimalstellen") for n in (0, 2, 3, 4, 5, 6, 7, 8)],
    )


class Invoice(models.Model):
    document = models.OneToOneField("documents.Document", on_delete=models.CASCADE)
    tenant = models.ForeignKey("tenancy.Tenant", on_delete=models.CASCADE)
    xml = models.BinaryField()
    number = models.TextField()
    issued = models.DateField(null=True)
    supplier = models.TextField()
    supplier_key = models.CharField(max_length=64)
    currency = models.CharField(max_length=8)
    # Eligibility as a reference purchase, not as the current document.
    comparable = models.BooleanField()

    @property
    def can_compare_prices(self):
        return bool(self.issued and self.number and len(self.currency) == 3)

    class Meta:
        indexes = [
            models.Index(fields=["tenant", "-issued", "-document"]),
            models.Index(fields=["supplier_key", "currency", "-issued"]),
        ]


class Position(models.Model):
    review_symbol = models.CharField(max_length=16, blank=True, default="")
    invoice = models.ForeignKey(Invoice, on_delete=models.CASCADE)
    ordinal = models.PositiveIntegerField()
    sku = models.TextField()
    article_key = models.CharField(max_length=64, blank=True)
    name = models.TextField()
    description = models.TextField()
    unit = models.TextField()
    quantity = models.DecimalField(max_digits=30, decimal_places=10, null=True)
    net = models.DecimalField(max_digits=30, decimal_places=10, null=True)
    price = models.DecimalField(max_digits=38, decimal_places=8, null=True)
    tax = models.DecimalField(max_digits=30, decimal_places=10, null=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["invoice", "ordinal"], name="unique_invoice_position"
            )
        ]
        indexes = [models.Index(fields=["article_key", "invoice"])]


class InvoiceStatistics(models.Model):
    tenant = models.OneToOneField("tenancy.Tenant", on_delete=models.CASCADE)
    updated = models.DateTimeField(auto_now=True)
    lease_until = models.DateTimeField(null=True)
    metrics = models.JSONField(default=dict)
