import logging
from datetime import timedelta

from celery import shared_task
from django.core.files.storage import default_storage
from django.db import connection
from django.db.models import Count, Q, Sum
from django.db.models.functions import Length
from django.utils import timezone

from doksio.documents.models import Document, DocumentFile
from doksio.tenancy.models import Tenant

from .catalog import index_invoice
from .models import Invoice, InvoiceStatistics, Position
from .zugferd import extract_einvoice_from_file

logger = logging.getLogger(__name__)


def missing(tenant_id):
    return Document.objects.filter(tenant_id=tenant_id, invoice__isnull=True).exclude(
        einvoice_data={}
    )


@shared_task
def backfill_invoices():
    for tenant_id in Tenant.objects.values_list("pk", flat=True):
        if missing(tenant_id).exists():
            schedule_batch(tenant_id)


def schedule_batch(tenant_id):
    # A short lease prevents overlapping manual and scheduled runs.
    state, _ = InvoiceStatistics.objects.get_or_create(tenant_id=tenant_id)
    if (
        not InvoiceStatistics.objects.filter(pk=state.pk)
        .filter(Q(lease_until__isnull=True) | Q(lease_until__lt=timezone.now()))
        .update(lease_until=timezone.now() + timedelta(minutes=10))
    ):
        return False
    try:
        index_batch.delay(tenant_id)
    except Exception:
        InvoiceStatistics.objects.filter(pk=state.pk).update(lease_until=None)
        raise
    return True


@shared_task
def index_batch(tenant_id, after=0):
    documents = list(missing(tenant_id).filter(pk__gt=after).order_by("pk")[:50])
    for document in documents:
        try:
            original = document.files.get(file_kind=DocumentFile.Kind.ORIGINAL)
            with default_storage.open(original.storage_key, "rb") as source:
                extracted = extract_einvoice_from_file(
                    source, original.content_type, original.original_filename
                )
            if extracted:
                index_invoice(document, extracted)
                if extracted.data.get("delivery_references"):
                    document.einvoice_data.update(extracted.data)
                    document.save(update_fields=["einvoice_data"])
            else:
                logger.warning("Keine XML für Dokument %s", document.pk)
        except Exception:
            logger.exception(
                "E-Rechnung %s konnte nicht nachgetragen werden", document.pk
            )
    if len(documents) == 50:
        InvoiceStatistics.objects.filter(tenant_id=tenant_id).update(
            lease_until=timezone.now() + timedelta(minutes=10)
        )
        index_batch.delay(tenant_id, documents[-1].pk)
    else:
        InvoiceStatistics.objects.filter(tenant_id=tenant_id).update(lease_until=None)
        refresh_statistics.delay(tenant_id)


def storage(tenant_id, counts):
    if connection.vendor != "postgresql":
        xml = (
            Invoice.objects.filter(tenant_id=tenant_id).aggregate(
                size=Sum(Length("xml"))
            )["size"]
            or 0
        )
        return {"xml": xml}
    # Count XML and the existing document JSON separately from the normalized rows.
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT COALESCE(sum(pg_column_size(i.xml)),0),
                   COALESCE(sum(pg_column_size(ROW(i.id,i.document_id,i.tenant_id,i.number,
                       i.issued,i.supplier,i.supplier_key,i.currency,i.comparable))
                       + pg_column_size(d.einvoice_data)),0)
            FROM einvoices_invoice i JOIN documents_document d ON d.id=i.document_id
            WHERE i.tenant_id=%s
        """,
            [tenant_id],
        )
        xml, structured = cursor.fetchone()
        cursor.execute(
            """
            SELECT COALESCE(sum(pg_column_size(p)),0)
            FROM einvoices_position p JOIN einvoices_invoice i ON i.id=p.invoice_id
            WHERE i.tenant_id=%s
        """,
            [tenant_id],
        )
        structured += cursor.fetchone()[0]
        indexes = 0
        for model, count in [
            (Invoice, counts["invoices"]),
            (Position, counts["positions"]),
        ]:
            cursor.execute(
                "SELECT pg_indexes_size(%s::regclass)", [model._meta.db_table]
            )
            indexes += round(
                cursor.fetchone()[0] * count / max(model.objects.count(), 1)
            )
    total = structured + xml + indexes
    return dict(
        xml=xml,
        structured=structured,
        indexes=indexes,
        total=total,
        average=round(total / max(counts["invoices"], 1)),
    )


@shared_task
def refresh_statistics(tenant_id=None):
    if tenant_id is None:
        for pk in Tenant.objects.values_list("pk", flat=True):
            refresh_statistics.delay(pk)
        return
    counts = Position.objects.filter(invoice__tenant_id=tenant_id).aggregate(
        positions=Count("pk"),
        articles=Count("article_key", distinct=True, filter=~Q(article_key="")),
    )
    counts["invoices"] = Invoice.objects.filter(tenant_id=tenant_id).count()
    counts["pending"] = missing(tenant_id).count()
    InvoiceStatistics.objects.update_or_create(
        tenant_id=tenant_id,
        defaults={"metrics": {**counts, **storage(tenant_id, counts)}},
    )
