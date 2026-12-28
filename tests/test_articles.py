from decimal import Decimal
from importlib import import_module
from types import SimpleNamespace

import pytest
from django.apps import apps
from django.contrib.auth import get_user_model
from django.db import connection
from django.urls import reverse

from doksio.accounts.models import TenantMembership
from doksio.accounts.services import EnsureDefaultTenantRoles
from doksio.documents.models import Document, DocumentFile, DocumentRelation
from doksio.documents.services import CreateDocumentSpace
from doksio.einvoices.catalog import allocated_nets, index_invoice, invoice_prices
from doksio.einvoices.models import InvoiceStatistics, Position
from doksio.einvoices.tasks import refresh_statistics
from doksio.einvoices.zugferd import ExtractedEInvoice, parse_invoice_xml
from doksio.tenancy.models import Tenant


@pytest.fixture
def setup_catalog(client, db):
    tenant = Tenant.objects.create(name="Beispiel", slug="demo")
    space = CreateDocumentSpace(tenant=tenant, name="Einkauf").execute()
    roles = EnsureDefaultTenantRoles(tenant=tenant).execute()
    user = get_user_model().objects.create_user(username="tester")
    TenantMembership.objects.create(tenant=tenant, user=user, role=roles["admin"])
    client.force_login(user)

    def purchase(
        day,
        amounts,
        unit="C62",
        supplier="Alpha",
        currency="EUR",
        box=space,
        sku="A1",
        name="Saft",
        type_code="380",
    ):
        data = dict(
            type_code=type_code,
            invoice_number=f"R-{day}",
            invoice_date=f"2026-10-{day:02}",
            seller_name=supplier,
            currency=currency,
            lines=[
                dict(
                    name=name,
                    article=sku,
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


@pytest.mark.parametrize("credit_type", ["381", "261"])
def test_credit_uses_but_never_replaces_purchase(client, setup_catalog, credit_type):
    tenant, _, buy = setup_catalog
    buy(1, [(2, "7.60")])
    same = buy(2, [(1, "3.80")], type_code=credit_type)
    changed = buy(3, [(1, "3.50")], type_code=credit_type)
    later = buy(4, [(1, "3.80")])
    response = client.get(reverse("articles", args=[tenant.slug]))
    lines = {p.invoice.document_id: p for p in response.context["page"]}
    for doc in (same, changed, later):
        assert lines[doc.pk].previous == Decimal("3.80")
        html = client.get(
            reverse("documents:einvoice", args=[tenant.slug, doc.pk])
        ).content.decode()
        assert "1 von 1 Positionen verglichen" in html
        assert html.count("data-price-history=") == 1
        assert ("table-warning" in html) == (doc == changed)
        if doc == changed:
            assert "Rechnung R-1 vom 01.10.2026" in html
    assert response.content.decode().count("invoice-unmatched") == 1
    assert response.content.decode().count("data-price-history=") == 3
    assert response.content.decode().count("data-price-info") == 1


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
    assert "3 von 4 Positionen verglichen" in content
    assert content.count("Rechnung R-2 vom 02.10.2026") == 2
    assert "R-7" not in content
    response = client.get(reverse("articles", args=[tenant.slug]))
    assert response.context["page"].paginator.count == 10
    assert "R-7" not in response.content.decode()


def test_sku_in_name_and_cent_rounding(client, setup_catalog):
    tenant, _, purchase = setup_catalog

    def buy(day, quantity, total, sku="54094"):
        return purchase(
            day,
            [(quantity, total)],
            unit="KGM",
            sku="",
            name=f"Art.-Nr.: {sku} Produkt {day}",
        )

    buy(1, 353, "1394.35")
    rounded = buy(2, "553.5", "2186.33")
    buy(3, 10, 10, "04094")
    current = buy(4, 597, "2268.60")
    url = reverse("articles", args=[tenant.slug])
    response = client.get(url, {"start": "04.10.2026"})
    assert "table-warning" in response.content.decode()
    assert "R-2 vom 02.10.2026" in response.content.decode()
    for doc, expected in [(rounded, 0), (current, 1)]:
        content = client.get(
            reverse("documents:einvoice", args=[tenant.slug, doc.pk])
        ).content.decode()
        assert content.count("table-warning") == expected


def test_filter_and_access(client, setup_catalog):
    tenant, role, purchase = setup_catalog
    purchase(1, [(24, 30)])
    purchase(2, [(2, 8)])
    url = reverse("articles", args=[tenant.slug])
    response = client.get(url, {"q": "saft", "maximum": "1,50", "start": "01.10.2026"})
    assert response.context["page"].paginator.count == 1
    assert response.context["page"][0].price == Decimal("1.25")
    assert "invoice-unmatched" in response.content.decode()
    assert Position.objects.count() == 2
    role.permissions.remove(role.permissions.get(code="articles.view"))
    assert client.get(url).status_code == 403
    doc = Position.objects.first().invoice.document
    content = client.get(
        reverse("documents:einvoice", args=[tenant.slug, doc.pk])
    ).content.decode()
    assert "fehlt das Recht" in content
    assert "table-warning" not in content


def test_price_popup_and_settings(setup_catalog, client):
    tenant, _, buy = setup_catalog
    old = buy(1, [(1, 4)])
    current = buy(2, [(1000, "3500.00")])
    url = reverse("settings_einvoices", args=[tenant.slug])
    assert (
        client.post(
            url, {"amount_format": "de", "decimals": "2", "unit_format": "short"}
        ).status_code
        == 302
    )
    viewer = reverse("documents:einvoice", args=[tenant.slug, current.pk])
    html = client.get(viewer).content.decode()
    assert '<tr class="table-warning">' in html
    assert "↓" in html and "3.500,00" in html
    assert "Zuvor 4,00" in html and "Jetzt 3,50" in html
    assert "-12,50 %" in html
    articles = client.get(reverse("articles", args=[tenant.slug])).content.decode()
    assert '<tr class="table-warning">' not in articles
    assert 'fw-semibold table-warning"' in articles
    assert 'popover="auto"' in articles and "invoice-prices.js" in articles
    assert "↓" in articles and "-12,50 %" in articles
    assert "Zuvor 4,00" in articles and "Jetzt 3,50" in articles
    history = reverse(
        "price_history", args=[tenant.slug, current.invoice.position_set.get().pk]
    )
    plot = client.get(history).content.decode()
    assert "3,50 EUR je ST" in plot and "4,00 EUR je ST" in plot
    printed = client.get(
        reverse("articles", args=[tenant.slug]), {"print": "all"}
    ).content.decode()
    assert "3,50 EUR" in printed and "Zuvor 4,00" in printed
    assert reverse("documents:detail", args=[tenant.slug, old.pk]) in articles
    assert 'target="_blank"' in html
    assert reverse("documents:detail", args=[tenant.slug, old.pk]) in html
    assert (
        "3,50 EUR"
        in client.get(reverse("articles", args=[tenant.slug])).content.decode()
    )
    assert (
        client.post(
            url,
            {"amount_format": "original", "decimals": "", "unit_format": "original"},
        ).status_code
        == 302
    )
    assert "3500.00" in client.get(viewer).content.decode()


def test_position_review(client, setup_catalog):
    tenant, role, buy = setup_catalog
    doc = buy(1, [(1, 2), (1, 3)])
    other = buy(2, [(1, 2)])
    first, second = doc.invoice.position_set.order_by("ordinal")
    viewer = reverse("documents:einvoice", args=[tenant.slug, doc.pk])

    def endpoint(slug, doc_id):
        return reverse(
            "documents:einvoice_position_review", args=[slug, doc_id, first.pk]
        )

    url = endpoint(tenant.slug, doc.pk)
    assert client.get(url).status_code == 405
    assert client.post(url, {"symbol": "unknown", "previous": ""}).status_code == 400
    payload = {"symbol": "check", "previous": ""}
    assert client.post(endpoint(tenant.slug, other.pk), payload).status_code == 404
    foreign = Tenant.objects.create(name="Other", slug="other")
    assert client.post(endpoint(foreign.slug, doc.pk), payload).status_code == 403
    assert client.post(url, payload).status_code == 200
    assert client.post(url, payload).status_code == 409
    previous = "check"
    for symbol in ["question", "exclamation", ""]:
        html = client.get(viewer).content.decode()
        assert html.count("data-position-review=") == 2
        assert f'data-symbol="{previous}"' in html
        assert (
            client.post(url, {"symbol": symbol, "previous": previous}).status_code
            == 200
        )
        previous = symbol
    first.refresh_from_db()
    second.refresh_from_db()
    assert first.review_symbol == second.review_symbol == ""
    role.can_access_all_document_spaces = False
    role.save()
    assert client.post(url, payload).status_code == 403


@pytest.mark.parametrize(
    "mode,label", [("short", "KA"), ("long", "Karton"), ("original", "XCT")]
)
def test_unit_display(client, setup_catalog, mode, label):
    tenant, _, buy = setup_catalog
    buy(1, [(1, 5)], unit="XCT")
    doc = buy(2, [(2, 8)], unit="XCT")
    buy(3, [(2, 7)], unit="ZZZ")
    settings = reverse("settings_einvoices", args=[tenant.slug])
    assert (
        client.post(
            settings, {"amount_format": "de", "decimals": "2", "unit_format": mode}
        ).status_code
        == 302
    )
    viewer = reverse("documents:einvoice", args=[tenant.slug, doc.pk])
    assert f"Netto je {label}" in client.get(viewer).content.decode()
    articles = reverse("articles", args=[tenant.slug])
    assert "2 ZZZ" in client.get(articles).content.decode()
    for term in ["KA", "XCT", "Karton"]:
        result = client.get(articles, {"unit": term})
        assert result.context["page"].paginator.count == 2
        assert f"2 {label}" in result.content.decode()
    assert f"2 {label}" in client.get(articles, {"print": "all"}).content.decode()
    assert doc.invoice.position_set.get().unit == "XCT"


def test_development_filter_and_print(client, setup_catalog):
    tenant, _, buy = setup_catalog
    buy(1, [(1, 4)])
    buy(2, [(1, 4)])
    buy(3, [(1, 5)] * 41)
    url = reverse("articles", args=[tenant.slug])
    missing = client.get(url, {"development": "missing"})
    assert missing.context["page"].paginator.count == 1
    assert missing.context["page"][0].invoice.number == "R-1"
    filters = {"development": "changed", "start": "03.10.2026"}
    changed = client.get(url, filters)
    assert changed.context["page"].paginator.count == 41
    assert "Alle Treffer drucken (41)" in changed.content.decode()
    single = client.get(url, {**filters, "page": 2, "print": "page"})
    assert single.content.decode().count("Zuvor 4") == 1
    full = client.get(url, {**filters, "print": "all"})
    assert full.content.decode().count("Zuvor 4") == 41
    assert "Nur Änderungen" in full.content.decode()
    assert "app-sidebar" not in full.content.decode()


def test_price_history(setup_catalog, client):
    tenant, role, buy = setup_catalog
    old = buy(1, [(3, 3), (1, 5)])
    html = client.get(
        reverse("documents:einvoice", args=[tenant.slug, old.pk])
    ).content.decode()
    assert html.count("data-price-info") == 2
    assert 'id="price-missing-2"' in html
    assert "kein passender früherer Einkaufspreis" in html
    assert "data-price-history=" not in html
    buy(2, [(2, 4)])
    buy(2, [(1, 8)], type_code="381")
    buy(3, [(1, 7)], unit="KG")
    current = buy(4, [(1, 4)])
    url = reverse(
        "price_history", args=[tenant.slug, current.invoice.position_set.get().pk]
    )
    assert url in client.get(reverse("articles", args=[tenant.slug])).content.decode()
    response = client.get(url)
    assert response.context["start"].isoformat() == "2025-10-04"
    assert [p["price"] for p in response.context["points"]] == ["2", "2", "4"]
    assert response.context["price_path"] == "M992 190 L995 190 L1000 10"
    assert response.content.decode().count('class="price-point"') == 3
    assert "02.10.2026 · Rechnung R-2 · 2 EUR je ST" in response.content.decode()
    assert (
        reverse("documents:detail", args=[tenant.slug, old.pk])
        in response.content.decode()
    )
    filtered = client.get(url, {"start": "04.10.2026", "end": "04.10.2026"})
    assert len(filtered.context["points"]) == 1
    assert (
        "Startdatum"
        in client.get(
            url, {"start": "04.10.2026", "end": "01.10.2026"}
        ).content.decode()
    )
    role.can_access_all_document_spaces = False
    role.save()
    assert client.get(url).status_code == 404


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


def test_discounted_viewer(client, setup_catalog):
    tenant, _, buy = setup_catalog
    old = buy(1, [(1, 10)], unit="XCT")
    current = buy(2, [(16, "142.08")], unit="XCT")
    data = current.einvoice_data
    data["lines"][0].update(price="0.3703", basis="0.0417", tax="19")
    data["discounts"] = []
    current.save()
    url = reverse("documents:einvoice", args=[tenant.slug, current.pk])
    html = client.get(url).content.decode()
    details, prices = html.split("</details>", 1)
    assert "0.3703 EUR je 0.0417" in details
    assert "8.88" in prices and "0.3703" not in prices and "0.0417" not in prices
    assert (
        "invoice-unmatched"
        in client.get(
            reverse("documents:einvoice", args=[tenant.slug, old.pk])
        ).content.decode()
    )
    current.invoice.delete()
    data["discounts"] = [dict(amount="16.00", tax="19", category="", reason="Bonus")]
    current.save()
    invoice = index_invoice(current, ExtractedEInvoice("test.xml", "<Invoice/>", data))
    assert invoice.position_set.get().price == Decimal("7.88")
    html = client.get(url).content.decode()
    assert "7.88" in html and "Rechnungsrabatte" in html and "Bonus" in html


@pytest.mark.parametrize(
    "quantity,total,discount",
    [
        (1, "7.87", "0.50"),
        (3, "23.60", "1.50"),
        (4, "31.46", "2.01"),
        (5, "39.33", "2.51"),
        (6, "47.20", "3.01"),
        (8, "62.93", "4.01"),
        (10, "78.66", "5.02"),
    ],
)
def test_price_independent_of_quantity(quantity, total, discount):
    row = dict(
        price="8.368",
        quantity=str(quantity),
        total=total,
        adjustments=[dict(charge="false", reason="Discount 6.00%", amount=discount)],
    )
    assert invoice_prices({"lines": [row]})[1] == [Decimal("7.86592")]
    row["adjustments"][0]["reason"] = "Rabatt 20 %"
    assert invoice_prices({"lines": [row]})[1] == [
        (Decimal(total) / quantity).quantize(Decimal("1e-8"))
    ]


def test_precise_ubl_with_surcharge_and_header_discount():
    data = parse_invoice_xml(b"""<Invoice>
      <AllowanceCharge><ChargeIndicator>false</ChargeIndicator>
        <MultiplierFactorNumeric>10</MultiplierFactorNumeric><Amount>2.42</Amount>
      </AllowanceCharge>
      <InvoiceLine><InvoicedQuantity>3</InvoicedQuantity>
        <LineExtensionAmount>24.24</LineExtensionAmount>
        <AllowanceCharge><ChargeIndicator>true</ChargeIndicator>
          <MultiplierFactorNumeric>1</MultiplierFactorNumeric><Amount>0.24</Amount>
        </AllowanceCharge>
        <Price><PriceAmount>16</PriceAmount><BaseQuantity>2</BaseQuantity></Price>
      </InvoiceLine></Invoice>""")
    nets, prices, _ = invoice_prices(data)
    assert nets == [Decimal("21.82")]
    assert prices == [Decimal("7.272")]


def test_reprice_existing_invoice(setup_catalog, client):
    tenant, _, buy = setup_catalog
    doc = buy(1, [(8, "62.93")])
    xml = b"""<CrossIndustryInvoice><SupplyChainTradeTransaction>
    <IncludedSupplyChainTradeLineItem>
      <SpecifiedLineTradeAgreement><NetPriceProductTradePrice>
        <ChargeAmount>8.368</ChargeAmount>
      </NetPriceProductTradePrice></SpecifiedLineTradeAgreement>
      <BilledQuantity unitCode="C62">8</BilledQuantity>
      <SpecifiedLineTradeSettlement>
        <SpecifiedTradeAllowanceCharge>
          <ChargeIndicator><Indicator>false</Indicator></ChargeIndicator>
          <ActualAmount>4.01</ActualAmount><Reason>Discount 6.00%</Reason>
        </SpecifiedTradeAllowanceCharge>
        <SpecifiedTradeSettlementLineMonetarySummation>
          <LineTotalAmount>62.93</LineTotalAmount>
        </SpecifiedTradeSettlementLineMonetarySummation>
      </SpecifiedLineTradeSettlement>
    </IncludedSupplyChainTradeLineItem>
    </SupplyChainTradeTransaction></CrossIndustryInvoice>"""
    doc.invoice.xml = xml
    doc.invoice.save()
    doc.invoice.position_set.update(review_symbol="check")
    migrate = import_module(
        "doksio.einvoices.migrations.0007_precise_prices"
    ).recalculate
    for _ in range(2):
        migrate(apps, SimpleNamespace(connection=connection))
    line = doc.invoice.position_set.get()
    assert line.review_symbol == "check"
    assert line.price == Decimal("7.86592")
    assert line.net == Decimal("62.93")
    history = client.get(reverse("price_history", args=[tenant.slug, line.pk]))
    assert history.context["points"][0]["price"] == "7.86592"
    assert (
        "7.86592"
        in client.get(
            reverse("documents:einvoice", args=[tenant.slug, doc.pk])
        ).content.decode()
    )
    later = buy(2, [(1, 10)])
    html = client.get(
        reverse("documents:einvoice", args=[tenant.slug, later.pk])
    ).content.decode()
    assert "Zuvor 7.86592" in html


def test_delivery_backfill_and_grouping(setup_catalog, client):
    tenant, _, buy = setup_catalog
    doc = buy(1, [(1, 2)] * 4)
    rows = []
    for i, (ref, stamp) in enumerate(
        [
            ("LS-A", "20261001"),
            ("LS-B", "20261002"),
            ("LS-A", "20261001"),
            ("OTHER", ""),
        ]
    ):
        rows.append(f"""<IncludedSupplyChainTradeLineItem>
          <SpecifiedTradeProduct><Name>Produkt-{i}</Name></SpecifiedTradeProduct>
          <SpecifiedLineTradeAgreement><AdditionalReferencedDocument>
            <IssuerAssignedID>{ref}</IssuerAssignedID><LineID>00{i}</LineID>
            <TypeCode>130</TypeCode><FormattedIssueDateTime>
              <DateTimeString>{stamp}</DateTimeString>
            </FormattedIssueDateTime>
          </AdditionalReferencedDocument></SpecifiedLineTradeAgreement>
        </IncludedSupplyChainTradeLineItem>""")
    doc.invoice.xml = (
        "<CrossIndustryInvoice>" + "".join(rows) + "</CrossIndustryInvoice>"
    ).encode()
    doc.invoice.save()
    doc.invoice.position_set.filter(ordinal=2).update(review_symbol="question")
    doc.einvoice_data.update(discounts=[], delivery_references=[])
    doc.save()
    migrate = import_module("doksio.einvoices.migrations.0008_delivery_references")
    for _ in range(2):
        migrate.backfill(apps, SimpleNamespace(connection=connection))
    doc.refresh_from_db()
    assert doc.einvoice_data["lines"][2]["delivery"]["position"] == "002"
    html = client.get(
        reverse("documents:einvoice", args=[tenant.slug, doc.pk])
    ).content.decode()
    assert html.count('data-delivery-search="LS-A"') == 1
    assert "Lieferdatum 01.10.2026" in html
    assert "Ohne Lieferscheinzuordnung" in html
    assert (
        html.index("Produkt-2")
        < html.index('data-symbol="question"')
        < html.index("Produkt-1")
    )
    url = reverse("documents:relation_picker_search", args=[tenant.slug, doc.pk])
    assert client.get(url).json()["delivery_references"] == ["LS-A", "LS-B"]


@pytest.mark.parametrize("number", ["", "LS-42"])
def test_only_structured_header_delivery(setup_catalog, client, number):
    tenant, _, buy = setup_catalog
    doc = buy(1, [(1, 2)])
    data = parse_invoice_xml(f"""<CrossIndustryInvoice>
      <ExchangedDocument><IncludedNote>
        <Content>Basierend auf Lieferungen 1234567. 1234568.</Content>
      </IncludedNote></ExchangedDocument>
      <SupplyChainTradeTransaction>
        <IncludedSupplyChainTradeLineItem>
          <SpecifiedTradeProduct><Name>Saft</Name>
            <Description>Auftrag: AT123 vom 01.10.2026</Description>
          </SpecifiedTradeProduct>
        </IncludedSupplyChainTradeLineItem>
        <ApplicableHeaderTradeDelivery><DespatchAdviceReferencedDocument>
          <IssuerAssignedID>{number}</IssuerAssignedID>
        </DespatchAdviceReferencedDocument></ApplicableHeaderTradeDelivery>
      </SupplyChainTradeTransaction>
    </CrossIndustryInvoice>""")
    assert data["delivery_references"] == ([number] if number else [])
    assert "delivery" not in data["lines"][0]
    doc.einvoice_data.update(
        lines=data["lines"], delivery_references=data["delivery_references"]
    )
    doc.save()
    html = client.get(
        reverse("documents:einvoice", args=[tenant.slug, doc.pk])
    ).content.decode()
    assert ('data-delivery-search="LS-42"' in html) == bool(number)
    assert "Ohne Lieferscheinzuordnung" not in html
    assert "Lieferschein LS-42" not in html


@pytest.mark.parametrize(
    ("position", "fragment"),
    [
        ("1234,56,78", "#invoice-scroll=1234,56,78"),
        ("0,0,0", "#invoice-scroll=0,0,0"),
        ("", ""),
        ("12,foo,34", ""),
    ],
)
def test_link_invoice_returns_to_position(setup_catalog, client, position, fragment):
    tenant, _, buy = setup_catalog
    invoice = buy(1, [(1, 2)])
    delivery = Document.objects.create(
        tenant=tenant, space=invoice.space, title="LS-42"
    )
    url = (
        reverse("documents:detail", args=[tenant.slug, invoice.pk]) + "?nav_position=3"
    )
    response = client.post(
        url,
        {
            "action": "add_relation",
            "target_document_id": delivery.pk,
            "invoice_scroll": position,
        },
    )
    assert response.status_code == 302
    assert response.url == url + fragment


def test_linked_delivery_preview_requires_unique_match(setup_catalog, client):
    tenant, _, buy = setup_catalog
    doc = buy(1, [(1, 2)])
    doc.einvoice_data.update(discounts=[], delivery_references=["LS-42", "LS-4"])
    doc.save()
    url = reverse("documents:einvoice", args=[tenant.slug, doc.pk])
    related = Document.objects.create(tenant=tenant, space=doc.space, title="Scan")
    from doksio.search.models import DocumentSearchIndex

    DocumentSearchIndex.objects.create(
        tenant=tenant, document=related, title="Scan", ocr_text="Nummer: ls-42."
    )
    pdf = DocumentFile.objects.create(
        tenant=tenant,
        document=related,
        original_filename="scan.pdf",
        storage_key="test/scan.pdf",
        content_type="application/pdf",
        version=1,
        byte_size=10,
        sha256="a" * 64,
    )
    assert 'data-delivery-search="LS-42"' in client.get(url).content.decode()
    DocumentRelation.objects.create(
        tenant=tenant, first_document=doc, second_document=related
    )
    html = client.get(url).content.decode()
    assert 'data-delivery-search="LS-4"' in html
    assert 'data-delivery-search="LS-42"' not in html
    assert "Verknüpft: </span>LS-42" in html
    detail = reverse("documents:detail", args=[tenant.slug, related.pk])
    assert f'data-preview-document-url="{detail}"' in html
    assert "data-document-quick-preview" in html
    assert reverse("documents:download", args=[tenant.slug, pdf.pk]) in html
    other = Document.objects.create(tenant=tenant, space=doc.space, title="LS-42")
    DocumentRelation.objects.create(
        tenant=tenant, first_document=doc, second_document=other
    )
    assert 'data-delivery-search="LS-42"' in client.get(url).content.decode()
    other.status = Document.Status.DELETED
    other.save()
    assert "data-document-quick-preview" in client.get(url).content.decode()


def test_extended_delivery_backfill_and_details(setup_catalog, client):
    tenant, _, buy = setup_catalog
    doc = buy(1, [(2, 10)])
    doc.invoice.xml = b"""<CrossIndustryInvoice>
      <ExchangedDocument><ID>R-1</ID><TypeCode>84</TypeCode></ExchangedDocument>
      <SupplyChainTradeTransaction>
        <IncludedSupplyChainTradeLineItem>
          <AssociatedDocumentLineDocument>
            <IncludedNote><Content>Hinweis A</Content></IncludedNote>
          </AssociatedDocumentLineDocument>
          <SpecifiedTradeProduct>
            <Name>Produkt</Name><GlobalID schemeID="0160">12345670</GlobalID>
          </SpecifiedTradeProduct>
          <SpecifiedLineTradeAgreement>
            <GrossPriceProductTradePrice><ChargeAmount>6</ChargeAmount>
              <AppliedTradeAllowanceCharge><ChargeIndicator><Indicator>false</Indicator></ChargeIndicator>
                <ActualAmount>1</ActualAmount></AppliedTradeAllowanceCharge>
            </GrossPriceProductTradePrice>
            <NetPriceProductTradePrice><ChargeAmount>5</ChargeAmount></NetPriceProductTradePrice>
          </SpecifiedLineTradeAgreement>
          <SpecifiedLineTradeDelivery><BilledQuantity unitCode="H87">2</BilledQuantity>
            <DeliveryNoteReferencedDocument><IssuerAssignedID>000123</IssuerAssignedID>
              <FormattedIssueDateTime><DateTimeString>20261004</DateTimeString></FormattedIssueDateTime>
            </DeliveryNoteReferencedDocument>
          </SpecifiedLineTradeDelivery>
          <SpecifiedLineTradeSettlement>
            <SpecifiedTradeSettlementLineMonetarySummation><LineTotalAmount>10</LineTotalAmount></SpecifiedTradeSettlementLineMonetarySummation>
          </SpecifiedLineTradeSettlement>
        </IncludedSupplyChainTradeLineItem>
        <ApplicableHeaderTradeAgreement><BuyerOrderReferencedDocument><IssuerAssignedID>B-42</IssuerAssignedID></BuyerOrderReferencedDocument></ApplicableHeaderTradeAgreement>
        <ApplicableHeaderTradeDelivery>
          <DeliveryNoteReferencedDocument><IssuerAssignedID>123</IssuerAssignedID></DeliveryNoteReferencedDocument>
          <ShipToTradeParty><Name>Lager West</Name></ShipToTradeParty>
        </ApplicableHeaderTradeDelivery>
        <ApplicableHeaderTradeSettlement>
          <InvoiceCurrencyCode>EUR</InvoiceCurrencyCode>
          <SpecifiedTradeSettlementPaymentMeans><TypeCode>59</TypeCode></SpecifiedTradeSettlementPaymentMeans>
          <SpecifiedTradePaymentTerms><Description>3 % Skonto</Description>
            <DueDateDateTime><DateTimeString>20261031</DateTimeString></DueDateDateTime>
          </SpecifiedTradePaymentTerms>
          <SpecifiedTradeAllowanceCharge><ChargeIndicator><Indicator>true</Indicator></ChargeIndicator>
            <ActualAmount>4.50</ActualAmount><Reason>Versand</Reason>
          </SpecifiedTradeAllowanceCharge>
        </ApplicableHeaderTradeSettlement>
      </SupplyChainTradeTransaction></CrossIndustryInvoice>"""
    doc.invoice.save()
    doc.invoice.position_set.update(review_symbol="question")
    migration = import_module("doksio.einvoices.migrations.0009_viewer_details")
    for _ in range(2):
        migration.backfill(apps, SimpleNamespace(connection=connection))
    doc.refresh_from_db()
    assert set(doc.einvoice_data["delivery_references"]) == {"000123", "123"}
    assert doc.einvoice_data["discounts"] == []
    assert doc.invoice.position_set.get().price == Decimal("5")
    html = client.get(
        reverse("documents:einvoice", args=[tenant.slug, doc.pk])
    ).content.decode()
    for value in (
        "Belastungsanzeige",
        "B-42",
        "Lager West",
        "GTIN: 12345670",
        "Preisrabatt",
        "Hinweis A",
        "SEPA-Lastschrift",
        "31.10.2026",
        "3 % Skonto",
        "Versand",
        "+4.50 EUR",
        'data-symbol="question"',
        'data-delivery-search="000123"',
        "Lieferdatum 04.10.2026",
    ):
        assert value in html
    assert 'data-delivery-search="123"' not in html


def test_ubl_credit_reference_only_links_unique_visible_original(setup_catalog, client):
    tenant, _, buy = setup_catalog
    original = buy(1, [(1, 10)])
    doc = buy(2, [(1, 10)], type_code="381")
    parsed = parse_invoice_xml("""<CreditNote>
      <ID>G-2</ID><DocumentCurrencyCode>EUR</DocumentCurrencyCode>
      <BillingReference><InvoiceDocumentReference><ID>R-1</ID></InvoiceDocumentReference></BillingReference>
      <CreditNoteLine><CreditedQuantity unitCode="H87">1</CreditedQuantity>
        <InvoicePeriod><StartDate>2026-03-01</StartDate><EndDate>2026-03-04</EndDate></InvoicePeriod>
        <LineExtensionAmount>10</LineExtensionAmount><Item><Name>Saft</Name>
          <StandardItemIdentification>
            <ID schemeID="0160">1234</ID>
          </StandardItemIdentification>
        </Item>
      </CreditNoteLine><LegalMonetaryTotal><PayableAmount>10</PayableAmount></LegalMonetaryTotal>
    </CreditNote>""")
    assert parsed["lines"][0]["quantity"] == "1"
    doc.einvoice_data.update(parsed)
    doc.save()
    url = reverse("documents:einvoice", args=[tenant.slug, doc.pk])
    target = reverse("documents:detail", args=[tenant.slug, original.pk])
    html = client.get(url).content.decode()
    assert "Gutschriftsbetrag" in html and "01.03.2026 bis 04.03.2026" in html
    assert "Format oder Prüfziffer ungültig" in html
    assert f'href="{target}"' in html
    duplicate = buy(1, [(1, 10)])
    assert f'href="{target}"' not in client.get(url).content.decode()
    duplicate.status = Document.Status.DELETED
    duplicate.save()
    assert f'href="{target}"' in client.get(url).content.decode()


def test_ubl_delivery_line():
    data = parse_invoice_xml("""<Invoice><InvoiceLine><DespatchLineReference>
      <LineID>003</LineID><DocumentReference><ID>LS-3</ID>
      <IssueDate>2026-12-01</IssueDate></DocumentReference>
    </DespatchLineReference></InvoiceLine></Invoice>""")
    assert data["delivery_references"] == ["LS-3"]
    assert data["lines"][0]["delivery"]["position"] == "003"


def test_discount_groups():
    data = parse_invoice_xml(b"""<Invoice>
        <AllowanceCharge><ChargeIndicator>false</ChargeIndicator><Amount>1.01</Amount>
        <TaxCategory><ID>S</ID><Percent>19</Percent></TaxCategory></AllowanceCharge>
        <AllowanceCharge><ChargeIndicator>true</ChargeIndicator><Amount>4</Amount></AllowanceCharge>
        <InvoiceLine><AllowanceCharge><ChargeIndicator>false</ChargeIndicator>
        <Amount>2</Amount></AllowanceCharge></InvoiceLine></Invoice>""")
    assert len(data["discounts"]) == 1
    data["lines"] = [dict(total="10", tax=t, category="S") for t in ("19.0", "19", "7")]
    nets, discounts = allocated_nets(data)
    assert discounts[0]["applied"]
    assert nets == [Decimal("9.49"), Decimal("9.50"), Decimal("10")]
    cii = parse_invoice_xml(b"""<CrossIndustryInvoice><SupplyChainTradeTransaction>
        <ApplicableHeaderTradeSettlement><SpecifiedTradeAllowanceCharge>
        <ChargeIndicator><Indicator>false</Indicator></ChargeIndicator>
        <ActualAmount>1.01</ActualAmount><CategoryTradeTax><CategoryCode>S</CategoryCode>
        <RateApplicablePercent>19</RateApplicablePercent></CategoryTradeTax>
        </SpecifiedTradeAllowanceCharge></ApplicableHeaderTradeSettlement>
        </SupplyChainTradeTransaction></CrossIndustryInvoice>""")
    assert cii["discounts"] == data["discounts"]
