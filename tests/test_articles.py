from decimal import Decimal

import pytest
from django.contrib.auth import get_user_model
from django.urls import reverse

from doksio.accounts.models import TenantMembership
from doksio.accounts.services import EnsureDefaultTenantRoles
from doksio.documents.models import Document
from doksio.documents.services import CreateDocumentSpace
from doksio.einvoices.catalog import index_invoice
from doksio.einvoices.models import InvoiceStatistics, Position
from doksio.einvoices.tasks import refresh_statistics
from doksio.einvoices.zugferd import ExtractedEInvoice
from doksio.tenancy.models import Tenant


@pytest.fixture
def setup_catalog(client, db):
    tenant = Tenant.objects.create(name="Beispiel", slug="demo")
    space = CreateDocumentSpace(tenant=tenant, name="Einkauf").execute()
    roles = EnsureDefaultTenantRoles(tenant=tenant).execute()
    user = get_user_model().objects.create_user(username="tester")
    TenantMembership.objects.create(tenant=tenant, user=user, role=roles["admin"])
    client.force_login(user)

    def purchase(day, amounts, unit="C62", supplier="Alpha", currency="EUR", box=space):
        data = dict(
            invoice_number=f"R-{day}",
            invoice_date=f"2026-10-{day:02}",
            seller_name=supplier,
            currency=currency,
            lines=[
                dict(
                    name="Saft",
                    article="A1",
                    unit=unit,
                    quantity=str(q),
                    total=str(n),
                    price="99",
                )
                for q, n in amounts
            ],
        )
        document = Document.objects.create(
            tenant=tenant, space=box, einvoice_data=data, title="Test"
        )
        extracted = ExtractedEInvoice("example.xml", "<Invoice/>", data)
        index_invoice(document, extracted)
        index_invoice(document, extracted)
        return document

    return tenant, roles["admin"], purchase


def test_comparison(client, setup_catalog):
    tenant, role, purchase = setup_catalog
    current = purchase(10, [(1, 3), (1, 4), (1, 2), (0, 1)])
    purchase(1, [(1, 10)])
    purchase(2, [(3, 3), (1, 5)])
    purchase(3, [(1, 6)], unit="KG")
    purchase(4, [(1, 7)], supplier="Beta")
    purchase(5, [(1, 8)], currency="USD")
    removed = purchase(6, [(1, 9)])
    removed.status = Document.Status.DELETED
    removed.save()
    role.can_access_all_document_spaces = False
    role.save()
    role.document_spaces.add(current.space)
    hidden = CreateDocumentSpace(tenant=tenant, name="Privat").execute()
    purchase(7, [(1, 10)], box=hidden)
    content = client.get(
        reverse("documents:einvoice", args=[tenant.slug, current.pk])
    ).content.decode()
    assert content.count("table-warning") == 2
    assert content.count("Rechnung R-2 vom 02.10.2026") == 2
    assert "R-7" not in content
    response = client.get(reverse("articles", args=[tenant.slug]))
    assert response.context["page"].paginator.count == 10
    assert "R-7" not in response.content.decode()


def test_filter_and_access(client, setup_catalog):
    tenant, role, purchase = setup_catalog
    purchase(1, [(24, 30)])
    purchase(2, [(2, 8)])
    url = reverse("articles", args=[tenant.slug])
    response = client.get(url, {"q": "saft", "maximum": "1,50", "start": "01.10.2026"})
    assert response.context["page"].paginator.count == 1
    assert response.context["page"][0].price == Decimal("1.25")
    assert Position.objects.count() == 2
    role.permissions.remove(role.permissions.get(code="articles.view"))
    assert client.get(url).status_code == 403


def test_invoice_stats(setup_catalog, client, monkeypatch):
    tenant, _, purchase = setup_catalog
    purchase(1, [(1, 2), (2, 3)])
    refresh_statistics(tenant.pk)
    metrics = InvoiceStatistics.objects.get(tenant=tenant).metrics
    assert metrics["invoices"] == metrics["articles"] == 1
    assert metrics["positions"] == 2
    assert metrics["xml"] == len("<Invoice/>")
    url = reverse("documents:settings_invoices", args=[tenant.slug])
    assert client.get(url).context["pending"] == 0
    queued = []
    monkeypatch.setattr("doksio.einvoices.tasks.index_batch.delay", queued.append)
    assert client.post(url).status_code == 302
    assert client.post(url).status_code == 302
    assert queued == [tenant.pk]
