from __future__ import annotations

import json
import sys
import uuid
from datetime import date, timedelta
from io import BytesIO
from urllib.parse import quote

import pytest
from django.contrib.auth import get_user_model
from django.core.files.storage import default_storage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from django.utils import timezone

from doksio.accounts.models import (
    Notification,
    TenantMembership,
    TenantPermission,
    TenantRole,
    UserProfile,
)
from doksio.accounts.services import EnsureDefaultTenantRoles
from doksio.audit.models import AuditEvent
from doksio.documents.models import (
    Document,
    DocumentBoxMetadataLinkJob,
    DocumentBoxScanOptimizationJob,
    DocumentComment,
    DocumentFile,
    DocumentImportBatch,
    DocumentImportBatchItem,
    DocumentInbox,
    DocumentMetadataField,
    DocumentNavigationContext,
    DocumentRelation,
    DocumentReviewMarker,
    DocumentSpace,
    DocumentTitleRule,
)
from doksio.documents.navigation import document_ids_for_navigation_context
from doksio.documents.services import (
    AddDocumentComment,
    AddDocumentRelation,
    ApplyOcrMetadataRules,
    CreateDocumentBoxScanOptimizationJob,
    CreateDocumentFromUpload,
    CreateDocumentMetadataField,
    CreateDocumentSpace,
    OptimizeDocumentBoxScans,
    SaveDocumentMetadataChoiceList,
    SetDocumentTags,
    UpdateDocumentMetadata,
    pdf_page_count,
)
from doksio.documents.tasks import process_document_box_metadata_link_job
from doksio.documents.templatetags.doksio_extras import comment_body_with_mentions
from doksio.einvoices.zugferd import extract_einvoice_from_pdf
from doksio.exports.models import ExportRun, ExportRunItem
from doksio.ingestion.models import ImportJob, ImportSource, TenantSmtpSettings
from doksio.ocr.models import OcrJob
from doksio.search.models import DocumentSearchIndex
from doksio.search.services import RebuildDocumentSearchIndex
from doksio.tenancy.models import Tenant
from doksio.tenancy.services import BootstrapDemoTenant
from doksio.workflows.models import (
    WorkflowInstance,
    WorkflowStep,
    WorkflowTask,
    WorkflowTemplate,
)
from doksio.workflows.services import (
    CreateWorkflowStep,
    CreateWorkflowTemplate,
    StartWorkflowForDocument,
)


def _single_page_tiff_bytes() -> bytes:
    from PIL import Image

    output = BytesIO()
    image = Image.new("1", (32, 32), 1)
    image.save(output, format="TIFF")
    return output.getvalue()


def _large_bilevel_tiff_bytes() -> bytes:
    from PIL import Image, ImageDraw

    output = BytesIO()
    image = Image.new("1", (1200, 1600), 1)
    draw = ImageDraw.Draw(image)
    for y_position in range(120, 1450, 80):
        draw.line((80, y_position, 1120, y_position), fill=0, width=2)
    image.save(output, format="TIFF", compression="group4")
    return output.getvalue()


def _bloated_scanned_pdf_bytes() -> bytes:
    from PIL import Image, ImageDraw

    output = BytesIO()
    image = Image.new("1", (1200, 1600), 1)
    draw = ImageDraw.Draw(image)
    for y_position in range(120, 1450, 80):
        draw.line((80, y_position, 1120, y_position), fill=0, width=2)
    image.convert("RGB").save(output, format="PDF", resolution=300)
    return output.getvalue()


def _shadowed_scanned_pdf_bytes() -> bytes:
    from PIL import Image, ImageDraw

    output = BytesIO()
    image = Image.new("L", (1200, 1600), 255)
    draw = ImageDraw.Draw(image)
    draw.rectangle((0, 0, 1199, 95), fill=200)
    for y_position in range(120, 1450, 80):
        draw.line((80, y_position, 1120, y_position), fill=0, width=2)
    image.save(output, format="PDF", resolution=200)
    return output.getvalue()


def _sample_pdf_bytes(page_count: int = 3) -> bytes:
    import pypdfium2 as pdfium

    pdf = pdfium.PdfDocument.new()
    try:
        for page_number in range(page_count):
            pdf.new_page(595 + page_number, 842)
        output = BytesIO()
        pdf.save(output)
        return output.getvalue()
    finally:
        pdf.close()


def _sample_png_bytes() -> bytes:
    from PIL import Image, ImageDraw

    output = BytesIO()
    image = Image.new("RGB", (320, 480), "white")
    ImageDraw.Draw(image).rectangle((30, 40, 290, 440), outline="black", width=4)
    image.save(output, format="PNG")
    return output.getvalue()


def _zugferd_pdf_bytes() -> bytes:
    return b"""%PDF-1.4
<?xml version="1.0" encoding="UTF-8"?>
<rsm:CrossIndustryInvoice
  xmlns:rsm="urn:un:unece:uncefact:data:standard:CrossIndustryInvoice:100"
  xmlns:ram="urn:un:unece:uncefact:data:standard:ReusableAggregateBusinessInformationEntity:100"
  xmlns:udt="urn:un:unece:uncefact:data:standard:UnqualifiedDataType:100">
  <rsm:ExchangedDocumentContext>
    <ram:GuidelineSpecifiedDocumentContextParameter>
      <ram:ID>urn:factur-x.eu:1p0:basic</ram:ID>
    </ram:GuidelineSpecifiedDocumentContextParameter>
  </rsm:ExchangedDocumentContext>
  <rsm:ExchangedDocument>
    <ram:ID>RE-4711</ram:ID>
    <ram:IssueDateTime>
      <udt:DateTimeString format="102">20260707</udt:DateTimeString>
    </ram:IssueDateTime>
  </rsm:ExchangedDocument>
  <rsm:SupplyChainTradeTransaction>
    <ram:IncludedSupplyChainTradeLineItem>
      <ram:SpecifiedTradeProduct><ram:Name>Apfelsaft</ram:Name></ram:SpecifiedTradeProduct>
      <ram:SpecifiedLineTradeDelivery>
        <ram:BilledQuantity unitCode="C62">12</ram:BilledQuantity>
      </ram:SpecifiedLineTradeDelivery>
    </ram:IncludedSupplyChainTradeLineItem>
    <ram:ApplicableHeaderTradeAgreement>
      <ram:SellerTradeParty>
        <ram:Name>Muster GmbH</ram:Name>
      </ram:SellerTradeParty>
      <ram:BuyerTradeParty>
        <ram:Name>Acme GmbH</ram:Name>
      </ram:BuyerTradeParty>
    </ram:ApplicableHeaderTradeAgreement>
    <ram:ApplicableHeaderTradeSettlement>
      <ram:InvoiceCurrencyCode>EUR</ram:InvoiceCurrencyCode>
      <ram:ApplicableTradeTax>
        <ram:CalculatedAmount>7.00</ram:CalculatedAmount>
        <ram:TypeCode>VAT</ram:TypeCode>
        <ram:BasisAmount>100.00</ram:BasisAmount>
        <ram:CategoryCode>S</ram:CategoryCode>
        <ram:RateApplicablePercent>7.00</ram:RateApplicablePercent>
      </ram:ApplicableTradeTax>
      <ram:ApplicableTradeTax>
        <ram:CalculatedAmount>38.00</ram:CalculatedAmount>
        <ram:TypeCode>VAT</ram:TypeCode>
        <ram:BasisAmount>200.00</ram:BasisAmount>
        <ram:CategoryCode>S</ram:CategoryCode>
        <ram:RateApplicablePercent>19.00</ram:RateApplicablePercent>
      </ram:ApplicableTradeTax>
      <ram:SpecifiedTradeSettlementHeaderMonetarySummation>
        <ram:LineTotalAmount>300.00</ram:LineTotalAmount>
        <ram:TaxBasisTotalAmount>300.00</ram:TaxBasisTotalAmount>
        <ram:TaxTotalAmount>45.00</ram:TaxTotalAmount>
        <ram:GrandTotalAmount>345.00</ram:GrandTotalAmount>
        <ram:DuePayableAmount>345.00</ram:DuePayableAmount>
      </ram:SpecifiedTradeSettlementHeaderMonetarySummation>
    </ram:ApplicableHeaderTradeSettlement>
  </rsm:SupplyChainTradeTransaction>
</rsm:CrossIndustryInvoice>
%%EOF
"""


def _zugferd_xml_bytes() -> bytes:
    content = _zugferd_pdf_bytes()
    start = content.index(b"<?xml")
    end_marker = b"</rsm:CrossIndustryInvoice>"
    end = content.index(end_marker) + len(end_marker)
    return content[start:end]


def test_extract_einvoice_from_pdf_accepts_facturx_tuple(monkeypatch):
    class FakeFacturx:
        @staticmethod
        def get_xml_from_pdf(_pdf_file, **_kwargs):
            return "factur-x.xml", _zugferd_xml_bytes()

    monkeypatch.setitem(sys.modules, "facturx", FakeFacturx)

    extracted_invoice = extract_einvoice_from_pdf(BytesIO(b"%PDF-1.4\n"))

    assert extracted_invoice is not None
    assert extracted_invoice.source_filename == "factur-x.xml"
    assert extracted_invoice.data["invoice_number"] == "RE-4711"
    assert extracted_invoice.data["seller_name"] == "Muster GmbH"


@pytest.mark.django_db
def test_bootstrap_demo_tenant_is_idempotent():
    first_tenant, first_created = BootstrapDemoTenant().execute()
    second_tenant, second_created = BootstrapDemoTenant().execute()

    assert first_created is True
    assert second_created is False
    assert first_tenant == second_tenant
    assert Tenant.objects.count() == 1
    assert DocumentSpace.objects.filter(tenant=first_tenant).count() == 6


@pytest.mark.django_db
def test_document_space_hierarchy_builds_paths():
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    invoices = CreateDocumentSpace(
        tenant=tenant,
        name="Rechnungen",
        slug="rechnungen",
    ).execute()
    incoming = CreateDocumentSpace(
        tenant=tenant,
        parent=invoices,
        name="Eingangsrechnungen",
        slug="eingangsrechnungen",
    ).execute()

    assert invoices.path == "/rechnungen"
    assert incoming.path == "/rechnungen/eingangsrechnungen"


@pytest.mark.django_db
def test_document_space_allows_same_slug_under_different_parents():
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    invoices = CreateDocumentSpace(
        tenant=tenant,
        name="Rechnungen",
        slug="rechnungen",
    ).execute()
    contracts = CreateDocumentSpace(
        tenant=tenant,
        name="Verträge",
        slug="vertraege",
    ).execute()

    first_archive = CreateDocumentSpace(
        tenant=tenant,
        parent=invoices,
        name="Archiv",
        slug="archiv",
    ).execute()
    second_archive = CreateDocumentSpace(
        tenant=tenant,
        parent=contracts,
        name="Archiv",
        slug="archiv",
    ).execute()

    assert first_archive.path == "/rechnungen/archiv"
    assert second_archive.path == "/vertraege/archiv"


@pytest.mark.django_db
def test_create_document_from_upload_creates_document_file_and_audit_events():
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    space = CreateDocumentSpace(tenant=tenant, name="Rechnungen").execute()

    document, document_file = CreateDocumentFromUpload(
        tenant=tenant,
        title="Invoice 4711",
        space=space,
        file_obj=BytesIO(b"invoice content"),
        original_filename="invoice.pdf",
        content_type="application/pdf",
    ).execute()

    assert document.tenant == tenant
    assert document.space == space
    assert document.title == "Invoice 4711"
    assert document_file.document == document
    assert document_file.version == 1
    assert list(
        AuditEvent.objects.order_by("created_at").values_list("event_type", flat=True)
    ) == [
        "document.created",
        "document_file.stored",
    ]


@pytest.mark.django_db
def test_create_document_from_upload_creates_thumbnail_derivative(monkeypatch):
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    space = CreateDocumentSpace(tenant=tenant, name="Rechnungen").execute()

    monkeypatch.setattr(
        "doksio.documents.thumbnails._render_thumbnail_bytes",
        lambda _document_file: b"thumbnail-bytes",
    )

    document, document_file = CreateDocumentFromUpload(
        tenant=tenant,
        title="Bildbeleg",
        space=space,
        file_obj=BytesIO(b"image content"),
        original_filename="receipt.png",
        content_type="image/png",
        auto_start_ocr=False,
    ).execute()

    thumbnail = DocumentFile.objects.get(
        document=document,
        file_kind=DocumentFile.Kind.THUMBNAIL,
    )
    assert thumbnail.derivative_of == document_file
    assert thumbnail.content_type == "image/jpeg"
    assert thumbnail.original_filename == "receipt-thumbnail.jpg"
    assert thumbnail.byte_size == len(b"thumbnail-bytes")


@pytest.mark.django_db
def test_create_document_from_upload_converts_tiff_to_pdf_original(monkeypatch):
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    space = CreateDocumentSpace(tenant=tenant, name="Rechnungen").execute()

    monkeypatch.setattr(
        "doksio.documents.thumbnails._render_thumbnail_bytes",
        lambda _document_file: b"thumbnail-bytes",
    )

    document, document_file = CreateDocumentFromUpload(
        tenant=tenant,
        title="Scan",
        space=space,
        file_obj=BytesIO(_single_page_tiff_bytes()),
        original_filename="scan.tiff",
        content_type="image/tiff",
        auto_start_ocr=False,
    ).execute()

    thumbnail = DocumentFile.objects.get(
        document=document,
        file_kind=DocumentFile.Kind.THUMBNAIL,
    )
    assert document_file.file_kind == DocumentFile.Kind.ORIGINAL
    assert document_file.content_type == "application/pdf"
    assert document_file.original_filename == "scan.pdf"
    assert document_file.byte_size > 0
    assert document_file.sha256
    assert thumbnail.derivative_of == document_file
    assert not DocumentFile.objects.filter(content_type="image/tiff").exists()


@pytest.mark.django_db
def test_create_document_from_upload_attaches_zugferd_invoice_data():
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    space = CreateDocumentSpace(tenant=tenant, name="Rechnungen").execute()

    document, document_file = CreateDocumentFromUpload(
        tenant=tenant,
        title="",
        space=space,
        file_obj=BytesIO(_zugferd_pdf_bytes()),
        original_filename="invoice.pdf",
        content_type="application/pdf",
        auto_start_ocr=False,
    ).execute()

    document.refresh_from_db()
    assert document.title == "Muster GmbH: RE-4711 vom 07.07.2026"
    assert document.title_source == Document.TitleSource.EINVOICE
    assert document.einvoice_data["source"] == "zugferd"
    assert document.einvoice_data["syntax"] == "CII"
    assert document.einvoice_data["profile"] == "urn:factur-x.eu:1p0:basic"
    assert document.einvoice_data["invoice_number"] == "RE-4711"
    assert document.einvoice_data["seller_name"] == "Muster GmbH"
    assert document.einvoice_data["buyer_name"] == "Acme GmbH"
    assert document.einvoice_data["grand_total_amount"] == "345.00"
    assert document.einvoice_data["tax_breakdown"] == [
        {
            "category": "S",
            "rate": "7.00",
            "net_amount": "100.00",
            "tax_amount": "7.00",
        },
        {
            "category": "S",
            "rate": "19.00",
            "net_amount": "200.00",
            "tax_amount": "38.00",
        },
    ]
    assert AuditEvent.objects.filter(
        event_type="document_einvoice.detected",
        object_id=str(document.id),
    ).exists()


@pytest.mark.django_db
def test_create_document_from_upload_keeps_manual_title_for_einvoice():
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    space = CreateDocumentSpace(tenant=tenant, name="Rechnungen").execute()

    document, _document_file = CreateDocumentFromUpload(
        tenant=tenant,
        title="Manueller Titel",
        space=space,
        file_obj=BytesIO(_zugferd_pdf_bytes()),
        original_filename="invoice.pdf",
        content_type="application/pdf",
        auto_start_ocr=False,
    ).execute()

    document.refresh_from_db()
    assert document.title == "Manueller Titel"
    assert document.title_source == Document.TitleSource.MANUAL
    assert document.einvoice_data["invoice_number"] == "RE-4711"


@pytest.mark.django_db
def test_create_document_from_upload_uses_custom_einvoice_title_format():
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    space = CreateDocumentSpace(tenant=tenant, name="Rechnungen").execute()
    title_rule = DocumentTitleRule.objects.create(
        tenant=tenant,
        strategy=DocumentTitleRule.Strategy.EINVOICE,
        einvoice_format=(
            "{invoice_number} - {seller_name} - {grand_total_amount} {currency}"
        ),
        fallback_strategy=DocumentTitleRule.FallbackStrategy.AUTOMATIC,
    )
    title_rule.document_spaces.add(space)

    document, _document_file = CreateDocumentFromUpload(
        tenant=tenant,
        title="",
        space=space,
        file_obj=BytesIO(_zugferd_pdf_bytes()),
        original_filename="invoice.pdf",
        content_type="application/pdf",
        auto_start_ocr=False,
    ).execute()

    document.refresh_from_db()
    assert document.title == "RE-4711 - Muster GmbH - 345.00 EUR"
    assert document.title_source == Document.TitleSource.EINVOICE


@pytest.mark.django_db
def test_document_upload_view_creates_document(client):
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    space = CreateDocumentSpace(tenant=tenant, name="Rechnungen").execute()
    roles = EnsureDefaultTenantRoles(tenant=tenant).execute()
    user = get_user_model().objects.create_user(
        username="alice",
        password="secret",
    )
    TenantMembership.objects.create(
        tenant=tenant,
        user=user,
        role=roles["member"],
    )
    client.force_login(user)

    response = client.post(
        reverse("documents:upload", kwargs={"tenant_slug": tenant.slug}),
        {
            "title": "Invoice 4711",
            "space": space.id,
            "file": SimpleUploadedFile(
                "invoice.pdf",
                b"invoice content",
                content_type="application/pdf",
            ),
        },
    )

    document = Document.objects.get(tenant=tenant)
    document_file = DocumentFile.objects.get(document=document)
    assert response.status_code == 302
    assert response.headers["Location"] == reverse(
        "documents:detail",
        kwargs={"tenant_slug": tenant.slug, "document_id": document.id},
    )
    assert document.title == "Invoice 4711"
    assert document.space == space
    assert document_file.original_filename == "invoice.pdf"


@pytest.mark.django_db
def test_document_upload_view_creates_multiple_documents(client):
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    space = CreateDocumentSpace(tenant=tenant, name="Rechnungen").execute()
    roles = EnsureDefaultTenantRoles(tenant=tenant).execute()
    user = get_user_model().objects.create_user(
        username="alice",
        password="secret",
    )
    TenantMembership.objects.create(
        tenant=tenant,
        user=user,
        role=roles["member"],
    )
    client.force_login(user)

    response = client.post(
        reverse("documents:upload", kwargs={"tenant_slug": tenant.slug}),
        {
            "title": "Ignorierter Stapeltitel",
            "space": space.id,
            "file": [
                SimpleUploadedFile(
                    "invoice-1.pdf",
                    b"invoice content 1",
                    content_type="application/pdf",
                ),
                SimpleUploadedFile(
                    "invoice-2.pdf",
                    b"invoice content 2",
                    content_type="application/pdf",
                ),
            ],
        },
    )

    documents = Document.objects.filter(tenant=tenant).order_by("title")
    assert response.status_code == 302
    assert response.headers["Location"] == reverse(
        "documents:dashboard",
        kwargs={"tenant_slug": tenant.slug},
    )
    assert list(documents.values_list("title", flat=True)) == [
        "invoice-1",
        "invoice-2",
    ]
    assert DocumentFile.objects.filter(document__tenant=tenant).count() == 2


@pytest.mark.django_db
def test_document_batch_import_permission_defaults():
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    roles = EnsureDefaultTenantRoles(tenant=tenant).execute()

    assert roles["admin"].permissions.filter(code="documents.batch_import").exists()
    assert roles["member"].permissions.filter(code="documents.batch_import").exists()
    assert (
        not roles["viewer"]
        .permissions.filter(
            code="documents.batch_import",
        )
        .exists()
    )
    assert roles["admin"].permissions.filter(code="documents.split").exists()
    assert roles["member"].permissions.filter(code="documents.split").exists()
    assert not roles["viewer"].permissions.filter(code="documents.split").exists()


@pytest.mark.django_db
def test_inbox_access_is_scoped_by_role(client):
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    target = CreateDocumentSpace(tenant=tenant, name="Personal").execute()
    EnsureDefaultTenantRoles(tenant=tenant).execute()
    role = TenantRole.objects.create(
        tenant=tenant,
        name="Personal",
        slug="personal",
    )
    role.permissions.add(
        *TenantPermission.objects.filter(code__in=["inboxes.view", "inboxes.process"])
    )
    allowed_inbox = DocumentInbox.objects.create(
        tenant=tenant,
        name="Personal",
        slug="personal",
    )
    allowed_inbox.access_roles.add(role)
    allowed_inbox.allowed_target_spaces.add(target)
    blocked_inbox = DocumentInbox.objects.create(
        tenant=tenant,
        name="Buchhaltung",
        slug="buchhaltung",
    )
    blocked_inbox.allowed_target_spaces.add(target)
    allowed_batch = DocumentImportBatch.objects.create(
        tenant=tenant,
        inbox=allowed_inbox,
        title="Personalstapel",
    )
    blocked_batch = DocumentImportBatch.objects.create(
        tenant=tenant,
        inbox=blocked_inbox,
        title="Buchhaltungsstapel",
    )
    user = get_user_model().objects.create_user(
        username="personal",
        password="secret",
    )
    TenantMembership.objects.create(tenant=tenant, user=user, role=role)
    client.force_login(user)

    response = client.get(
        reverse("documents:inbox_list", kwargs={"tenant_slug": tenant.slug})
    )
    blocked_response = client.get(
        reverse(
            "documents:import_batch_detail",
            kwargs={"tenant_slug": tenant.slug, "batch_id": blocked_batch.id},
        )
    )
    allowed_response = client.get(
        reverse(
            "documents:import_batch_detail",
            kwargs={"tenant_slug": tenant.slug, "batch_id": allowed_batch.id},
        )
    )

    content = response.content.decode()
    assert response.status_code == 200
    assert "Personal" in content
    assert "Buchhaltungsstapel" not in content
    assert allowed_response.status_code == 200
    assert blocked_response.status_code == 403


@pytest.mark.django_db
def test_inbox_settings_use_filterable_checkbox_pickers_and_save_choices(client):
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    target = CreateDocumentSpace(tenant=tenant, name="Personal").execute()
    roles = EnsureDefaultTenantRoles(tenant=tenant).execute()
    user = get_user_model().objects.create_superuser(
        username="admin",
        password="secret",
    )
    client.force_login(user)

    form_response = client.get(
        reverse(
            "documents:settings_inbox_create",
            kwargs={"tenant_slug": tenant.slug},
        )
    )
    content = form_response.content.decode()
    assert form_response.status_code == 200
    assert content.count("data-choice-picker-panel") >= 2
    assert 'placeholder="Rollen filtern"' in content
    assert 'placeholder="Boxen filtern"' in content
    assert 'type="checkbox"' in content
    assert 'name="access_roles"' in content
    assert 'name="allowed_target_spaces"' in content
    assert '<select name="access_roles"' not in content
    assert '<select name="allowed_target_spaces"' not in content

    response = client.post(
        reverse(
            "documents:settings_inbox_create",
            kwargs={"tenant_slug": tenant.slug},
        ),
        {
            "name": "Personal",
            "slug": "personal",
            "description": "Vertrauliche Eingänge",
            "access_roles": [roles["admin"].id],
            "allowed_target_spaces": [target.id],
            "is_active": "on",
        },
    )

    inbox = DocumentInbox.objects.get(tenant=tenant, slug="personal")
    assert response.status_code == 302
    assert list(inbox.access_roles.all()) == [roles["admin"]]
    assert list(inbox.allowed_target_spaces.all()) == [target]


@pytest.mark.django_db
def test_inbox_batch_only_allows_configured_target_spaces(client):
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    personnel = CreateDocumentSpace(tenant=tenant, name="Personal").execute()
    invoices = CreateDocumentSpace(tenant=tenant, name="Rechnungen").execute()
    roles = EnsureDefaultTenantRoles(tenant=tenant).execute()
    inbox = DocumentInbox.objects.create(
        tenant=tenant,
        name="Personal",
        slug="personal",
    )
    inbox.allowed_target_spaces.add(personnel)
    batch = DocumentImportBatch.objects.create(
        tenant=tenant,
        inbox=inbox,
        title="Personalstapel",
    )
    item = DocumentImportBatchItem.objects.create(
        tenant=tenant,
        batch=batch,
        source_storage_key="tests/inbox/personnel.pdf",
        original_filename="personnel.pdf",
        content_type="application/pdf",
        byte_size=10,
    )
    user = get_user_model().objects.create_user(
        username="alice",
        password="secret",
    )
    TenantMembership.objects.create(
        tenant=tenant,
        user=user,
        role=roles["member"],
    )
    client.force_login(user)

    response = client.post(
        reverse(
            "documents:import_batch_item_assignment",
            kwargs={
                "tenant_slug": tenant.slug,
                "batch_id": batch.id,
                "item_id": item.id,
            },
        ),
        {f"item-{item.id}-target_space": str(invoices.id)},
    )

    item.refresh_from_db()
    assert response.status_code == 400
    assert item.target_space is None


@pytest.mark.django_db
def test_http_import_can_stage_file_in_inbox(client):
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    target = CreateDocumentSpace(tenant=tenant, name="Personal").execute()
    inbox = DocumentInbox.objects.create(
        tenant=tenant,
        name="Personal",
        slug="personal",
    )
    inbox.allowed_target_spaces.add(target)
    source = ImportSource.objects.create(
        tenant=tenant,
        document_inbox=inbox,
        name="Personal-Scanner",
        source_type=ImportSource.SourceType.HTTP_API,
        target_strategy=ImportSource.TargetStrategy.INBOX,
    )

    response = client.put(
        reverse(
            "ingestion:http_import",
            kwargs={"tenant_slug": tenant.slug, "source_id": source.id},
        ),
        data=b"%PDF-1.4\npersonnel",
        content_type="application/pdf",
        HTTP_X_DOKSIO_IMPORT_TOKEN=source.token,
        HTTP_X_DOKSIO_FILENAME="personal.pdf",
    )

    job = ImportJob.objects.get(source=source)
    assert response.status_code == 202
    assert response.json()["staged"] is True
    assert job.document is None
    assert job.inbox_item.batch.inbox == inbox
    assert job.inbox_item.original_filename == "personal.pdf"
    assert not Document.objects.filter(tenant=tenant).exists()


@pytest.mark.django_db
def test_document_import_batch_upload_creates_staged_items_with_suggestions(client):
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    inbox = CreateDocumentSpace(tenant=tenant, name="Posteingang").execute()
    invoices = CreateDocumentSpace(tenant=tenant, name="Rechnungen").execute()
    roles = EnsureDefaultTenantRoles(tenant=tenant).execute()
    user = get_user_model().objects.create_user(
        username="alice",
        password="secret",
    )
    TenantMembership.objects.create(
        tenant=tenant,
        user=user,
        role=roles["member"],
    )
    ImportSource.objects.create(
        tenant=tenant,
        document_space=inbox,
        name="Upload-Regeln",
        source_type=ImportSource.SourceType.UPLOAD,
        target_strategy=ImportSource.TargetStrategy.RULES,
        settings={
            "routing_rules": [
                {
                    "pattern": "rechnung-*",
                    "document_space_id": invoices.id,
                },
            ],
        },
    )
    client.force_login(user)

    response = client.post(
        reverse("documents:import_batch_upload", kwargs={"tenant_slug": tenant.slug}),
        {
            "title": "Teststapel",
            "file": [
                SimpleUploadedFile(
                    "rechnung-1.pdf",
                    b"%PDF-1.4\nfirst",
                    content_type="application/pdf",
                ),
                SimpleUploadedFile(
                    "vertrag.pdf",
                    b"%PDF-1.4\nsecond",
                    content_type="application/pdf",
                ),
            ],
        },
    )

    batch = DocumentImportBatch.objects.get(tenant=tenant)
    assert response.status_code == 302
    assert response.url == reverse(
        "documents:import_batch_detail",
        kwargs={"tenant_slug": tenant.slug, "batch_id": batch.id},
    )
    assert batch.title == "Teststapel"
    assert batch.items.count() == 2
    suggested_item = batch.items.get(original_filename="rechnung-1.pdf")
    fallback_item = batch.items.get(original_filename="vertrag.pdf")
    assert suggested_item.suggested_space == invoices
    assert suggested_item.target_space == invoices
    assert fallback_item.suggested_space == inbox
    assert default_storage.exists(suggested_item.source_storage_key)


@pytest.mark.django_db
def test_document_import_batch_detail_finalizes_documents(client):
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    invoices = CreateDocumentSpace(tenant=tenant, name="Rechnungen").execute()
    personnel = CreateDocumentSpace(tenant=tenant, name="Personal").execute()
    roles = EnsureDefaultTenantRoles(tenant=tenant).execute()
    user = get_user_model().objects.create_user(
        username="alice",
        password="secret",
    )
    TenantMembership.objects.create(
        tenant=tenant,
        user=user,
        role=roles["member"],
    )
    client.force_login(user)
    batch = DocumentImportBatch.objects.create(
        tenant=tenant,
        title="Teststapel",
        created_by=user,
    )
    first_storage_key = "tests/import-batches/first.pdf"
    second_storage_key = "tests/import-batches/second.pdf"
    default_storage.delete(first_storage_key)
    default_storage.delete(second_storage_key)
    first_storage_key = default_storage.save(
        first_storage_key,
        SimpleUploadedFile("first.pdf", b"first"),
    )
    second_storage_key = default_storage.save(
        second_storage_key,
        SimpleUploadedFile("second.pdf", b"second"),
    )
    first_item = DocumentImportBatchItem.objects.create(
        tenant=tenant,
        batch=batch,
        source_storage_key=first_storage_key,
        original_filename="first.pdf",
        content_type="application/pdf",
        byte_size=5,
        target_space=invoices,
    )
    second_item = DocumentImportBatchItem.objects.create(
        tenant=tenant,
        batch=batch,
        source_storage_key=second_storage_key,
        original_filename="second.pdf",
        content_type="application/pdf",
        byte_size=6,
        target_space=invoices,
    )

    response = client.post(
        reverse(
            "documents:import_batch_detail",
            kwargs={"tenant_slug": tenant.slug, "batch_id": batch.id},
        ),
        {
            "action": "finalize",
            f"item-{first_item.id}-target_space": str(invoices.id),
            f"item-{second_item.id}-target_space": str(personnel.id),
        },
    )

    assert response.status_code == 302
    batch.refresh_from_db()
    first_item.refresh_from_db()
    second_item.refresh_from_db()
    assert batch.status == DocumentImportBatch.Status.COMPLETED
    assert first_item.status == DocumentImportBatchItem.Status.IMPORTED
    assert first_item.imported_document.space == invoices
    assert second_item.status == DocumentImportBatchItem.Status.IMPORTED
    assert second_item.imported_document.space == personnel
    assert Document.objects.filter(tenant=tenant).count() == 2
    assert not default_storage.exists(first_storage_key)
    assert not default_storage.exists(second_storage_key)


@pytest.mark.django_db
def test_document_import_batch_list_shows_open_batches(client):
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    roles = EnsureDefaultTenantRoles(tenant=tenant).execute()
    user = get_user_model().objects.create_user(
        username="alice",
        password="secret",
    )
    TenantMembership.objects.create(
        tenant=tenant,
        user=user,
        role=roles["member"],
    )
    batch = DocumentImportBatch.objects.create(
        tenant=tenant,
        title="Offener Stapel",
        created_by=user,
    )
    DocumentImportBatchItem.objects.create(
        tenant=tenant,
        batch=batch,
        source_storage_key="tests/import-batches/open.pdf",
        original_filename="open.pdf",
        content_type="application/pdf",
        byte_size=4,
    )
    client.force_login(user)

    response = client.get(
        reverse("documents:import_batch_list", kwargs={"tenant_slug": tenant.slug}),
    )

    content = response.content.decode()
    assert response.status_code == 200
    assert "Offener Stapel" in content
    assert "Wieder aufnehmen" in content
    assert (
        reverse(
            "documents:import_batch_detail",
            kwargs={"tenant_slug": tenant.slug, "batch_id": batch.id},
        )
        in content
    )


@pytest.mark.django_db
def test_document_import_batch_detail_renders_staged_file_preview(client):
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    roles = EnsureDefaultTenantRoles(tenant=tenant).execute()
    user = get_user_model().objects.create_user(
        username="alice",
        password="secret",
    )
    TenantMembership.objects.create(
        tenant=tenant,
        user=user,
        role=roles["member"],
    )
    batch = DocumentImportBatch.objects.create(
        tenant=tenant,
        title="Offener Stapel",
        created_by=user,
    )
    storage_key = "tests/import-batches/preview.pdf"
    default_storage.delete(storage_key)
    storage_key = default_storage.save(
        storage_key,
        SimpleUploadedFile("preview.pdf", b"%PDF-1.4\npreview"),
    )
    item = DocumentImportBatchItem.objects.create(
        tenant=tenant,
        batch=batch,
        source_storage_key=storage_key,
        original_filename="preview.pdf",
        content_type="application/pdf",
        byte_size=16,
    )
    client.force_login(user)

    response = client.get(
        reverse(
            "documents:import_batch_detail",
            kwargs={"tenant_slug": tenant.slug, "batch_id": batch.id},
        )
    )

    preview_url = reverse(
        "documents:import_batch_item_preview",
        kwargs={
            "tenant_slug": tenant.slug,
            "batch_id": batch.id,
            "item_id": item.id,
        },
    )
    content = response.content.decode()
    assert response.status_code == 200
    assert "import-batch-preview" in content
    assert preview_url in content
    assert "preview.pdf" in content
    assert "data-import-batch-preview-trigger" in content
    assert "document-import-batch.js" in content
    assert "import-batch-item-pending" in content


@pytest.mark.django_db
def test_document_import_batch_assignment_is_saved_immediately(client):
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    invoices = CreateDocumentSpace(tenant=tenant, name="Rechnungen").execute()
    personnel = CreateDocumentSpace(tenant=tenant, name="Personal").execute()
    roles = EnsureDefaultTenantRoles(tenant=tenant).execute()
    user = get_user_model().objects.create_user(
        username="alice",
        password="secret",
    )
    TenantMembership.objects.create(
        tenant=tenant,
        user=user,
        role=roles["member"],
    )
    batch = DocumentImportBatch.objects.create(
        tenant=tenant,
        title="Offener Stapel",
        created_by=user,
    )
    item = DocumentImportBatchItem.objects.create(
        tenant=tenant,
        batch=batch,
        source_storage_key="tests/import-batches/assignment.pdf",
        original_filename="assignment.pdf",
        content_type="application/pdf",
        byte_size=10,
        target_space=invoices,
    )
    client.force_login(user)

    response = client.post(
        reverse(
            "documents:import_batch_item_assignment",
            kwargs={
                "tenant_slug": tenant.slug,
                "batch_id": batch.id,
                "item_id": item.id,
            },
        ),
        {
            f"item-{item.id}-target_space": str(personnel.id),
        },
    )

    item.refresh_from_db()
    assert response.status_code == 200
    assert response.json() == {
        "ok": True,
        "assigned": True,
        "skipped": False,
        "status": DocumentImportBatchItem.Status.STAGED,
        "status_label": "Bereit",
        "target_label": personnel.path,
    }
    assert item.target_space == personnel
    assert item.status == DocumentImportBatchItem.Status.STAGED


@pytest.mark.django_db
def test_document_import_batch_assignment_can_be_skipped_immediately(client):
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    invoices = CreateDocumentSpace(tenant=tenant, name="Rechnungen").execute()
    roles = EnsureDefaultTenantRoles(tenant=tenant).execute()
    user = get_user_model().objects.create_user(
        username="alice",
        password="secret",
    )
    TenantMembership.objects.create(
        tenant=tenant,
        user=user,
        role=roles["member"],
    )
    batch = DocumentImportBatch.objects.create(
        tenant=tenant,
        title="Offener Stapel",
        created_by=user,
    )
    item = DocumentImportBatchItem.objects.create(
        tenant=tenant,
        batch=batch,
        source_storage_key="tests/import-batches/skip.pdf",
        original_filename="skip.pdf",
        content_type="application/pdf",
        byte_size=10,
        target_space=invoices,
    )
    client.force_login(user)

    response = client.post(
        reverse(
            "documents:import_batch_item_assignment",
            kwargs={
                "tenant_slug": tenant.slug,
                "batch_id": batch.id,
                "item_id": item.id,
            },
        ),
        {
            f"item-{item.id}-target_space": str(invoices.id),
            f"item-{item.id}-skip": "on",
        },
    )

    item.refresh_from_db()
    assert response.status_code == 200
    assert response.json()["skipped"] is True
    assert response.json()["assigned"] is False
    assert item.status == DocumentImportBatchItem.Status.SKIPPED
    assert item.message == "Manuell übersprungen."


@pytest.mark.django_db
def test_document_import_batch_item_preview_returns_staged_file(client):
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    roles = EnsureDefaultTenantRoles(tenant=tenant).execute()
    user = get_user_model().objects.create_user(
        username="alice",
        password="secret",
    )
    TenantMembership.objects.create(
        tenant=tenant,
        user=user,
        role=roles["member"],
    )
    batch = DocumentImportBatch.objects.create(
        tenant=tenant,
        title="Offener Stapel",
        created_by=user,
    )
    storage_key = "tests/import-batches/inline.pdf"
    default_storage.delete(storage_key)
    storage_key = default_storage.save(
        storage_key,
        SimpleUploadedFile("inline.pdf", b"%PDF-1.4\ninline"),
    )
    item = DocumentImportBatchItem.objects.create(
        tenant=tenant,
        batch=batch,
        source_storage_key=storage_key,
        original_filename="inline.pdf",
        content_type="application/pdf",
        byte_size=15,
    )
    client.force_login(user)

    response = client.get(
        reverse(
            "documents:import_batch_item_preview",
            kwargs={
                "tenant_slug": tenant.slug,
                "batch_id": batch.id,
                "item_id": item.id,
            },
        )
    )

    assert response.status_code == 200
    assert response["Content-Type"] == "application/pdf"
    assert response["X-Frame-Options"] == "SAMEORIGIN"
    assert b"".join(response.streaming_content) == b"%PDF-1.4\ninline"


@pytest.mark.django_db
def test_document_import_batch_discard_deletes_staged_files(client):
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    roles = EnsureDefaultTenantRoles(tenant=tenant).execute()
    user = get_user_model().objects.create_user(
        username="alice",
        password="secret",
    )
    TenantMembership.objects.create(
        tenant=tenant,
        user=user,
        role=roles["member"],
    )
    client.force_login(user)
    batch = DocumentImportBatch.objects.create(
        tenant=tenant,
        title="Weg damit",
        created_by=user,
    )
    storage_key = "tests/import-batches/discard.pdf"
    default_storage.delete(storage_key)
    storage_key = default_storage.save(
        storage_key,
        SimpleUploadedFile("discard.pdf", b"discard"),
    )
    item = DocumentImportBatchItem.objects.create(
        tenant=tenant,
        batch=batch,
        source_storage_key=storage_key,
        original_filename="discard.pdf",
        content_type="application/pdf",
        byte_size=7,
    )

    response = client.post(
        reverse(
            "documents:import_batch_discard",
            kwargs={"tenant_slug": tenant.slug, "batch_id": batch.id},
        ),
    )

    assert response.status_code == 302
    assert response.url == reverse(
        "documents:import_batch_list",
        kwargs={"tenant_slug": tenant.slug},
    )
    batch.refresh_from_db()
    item.refresh_from_db()
    assert batch.status == DocumentImportBatch.Status.DISCARDED
    assert item.status == DocumentImportBatchItem.Status.SKIPPED
    assert not default_storage.exists(storage_key)
    assert AuditEvent.objects.filter(
        tenant=tenant,
        event_type="document_import_batch.discarded",
        object_id=str(batch.id),
    ).exists()


@pytest.mark.django_db
def test_document_upload_view_renders_dropzone_and_multiple_input(client):
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    CreateDocumentSpace(tenant=tenant, name="Rechnungen").execute()
    roles = EnsureDefaultTenantRoles(tenant=tenant).execute()
    user = get_user_model().objects.create_user(
        username="alice",
        password="secret",
    )
    TenantMembership.objects.create(
        tenant=tenant,
        user=user,
        role=roles["member"],
    )
    client.force_login(user)

    response = client.get(
        reverse("documents:upload", kwargs={"tenant_slug": tenant.slug}),
    )

    content = response.content.decode()
    assert response.status_code == 200
    assert "upload-dropzone" in content
    assert "data-upload-title-field" in content
    assert "Optional beim Einzelupload" in content
    assert "Titel je Dokument automatisch" in content
    assert "multiple" in content
    assert "document-upload.js" in content
    assert "document-upload.js?v=3" in content


@pytest.mark.django_db
def test_document_upload_view_uses_upload_import_strategy_without_selected_box(client):
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    space = CreateDocumentSpace(tenant=tenant, name="Rechnungen").execute()
    ImportSource.objects.create(
        tenant=tenant,
        document_space=space,
        name="Upload intelligent",
        source_type=ImportSource.SourceType.UPLOAD,
        target_strategy=ImportSource.TargetStrategy.INTELLIGENT,
        auto_start_ocr=False,
        start_workflows=False,
    )
    roles = EnsureDefaultTenantRoles(tenant=tenant).execute()
    user = get_user_model().objects.create_user(
        username="alice",
        password="secret",
    )
    TenantMembership.objects.create(
        tenant=tenant,
        user=user,
        role=roles["member"],
    )
    client.force_login(user)

    response = client.post(
        reverse("documents:upload", kwargs={"tenant_slug": tenant.slug}),
        {
            "title": "Invoice 4712",
            "space": "",
            "file": SimpleUploadedFile(
                "invoice-4712.pdf",
                b"invoice content via upload strategy",
                content_type="application/pdf",
            ),
        },
    )

    document = Document.objects.get(tenant=tenant)
    assert response.status_code == 302
    assert document.title == "Invoice 4712"
    assert document.space == space


@pytest.mark.django_db
def test_document_upload_view_requires_box_without_upload_strategy(client):
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    CreateDocumentSpace(tenant=tenant, name="Rechnungen").execute()
    roles = EnsureDefaultTenantRoles(tenant=tenant).execute()
    user = get_user_model().objects.create_user(
        username="alice",
        password="secret",
    )
    TenantMembership.objects.create(
        tenant=tenant,
        user=user,
        role=roles["member"],
    )
    client.force_login(user)

    response = client.post(
        reverse("documents:upload", kwargs={"tenant_slug": tenant.slug}),
        {
            "title": "Invoice 4713",
            "space": "",
            "file": SimpleUploadedFile(
                "invoice-4713.pdf",
                b"invoice content without upload strategy",
                content_type="application/pdf",
            ),
        },
    )

    assert response.status_code == 200
    assert not Document.objects.filter(tenant=tenant).exists()
    assert "aktive Upload-Importstrategie" in response.content.decode()


@pytest.mark.django_db
def test_document_upload_view_limits_boxes_by_additive_role_access(client):
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    allowed_space = CreateDocumentSpace(tenant=tenant, name="Rechnungen").execute()
    denied_space = CreateDocumentSpace(tenant=tenant, name="Verträge").execute()
    roles = EnsureDefaultTenantRoles(tenant=tenant).execute()
    roles["member"].can_access_all_document_spaces = False
    roles["member"].save(update_fields=["can_access_all_document_spaces"])
    roles["member"].document_spaces.set([allowed_space])
    user = get_user_model().objects.create_user(
        username="alice",
        password="secret",
    )
    TenantMembership.objects.create(
        tenant=tenant,
        user=user,
        role=roles["member"],
    )
    client.force_login(user)

    response = client.post(
        reverse("documents:upload", kwargs={"tenant_slug": tenant.slug}),
        {
            "title": "Contract",
            "space": denied_space.id,
            "file": SimpleUploadedFile(
                "contract.pdf",
                b"contract content",
                content_type="application/pdf",
            ),
        },
    )

    assert response.status_code == 200
    assert not Document.objects.filter(tenant=tenant).exists()


@pytest.mark.django_db
def test_document_upload_view_allows_empty_title(client):
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    space = CreateDocumentSpace(tenant=tenant, name="Rechnungen").execute()
    roles = EnsureDefaultTenantRoles(tenant=tenant).execute()
    user = get_user_model().objects.create_user(
        username="alice",
        password="secret",
    )
    TenantMembership.objects.create(
        tenant=tenant,
        user=user,
        role=roles["member"],
    )
    client.force_login(user)

    response = client.post(
        reverse("documents:upload", kwargs={"tenant_slug": tenant.slug}),
        {
            "title": "",
            "space": space.id,
            "file": SimpleUploadedFile(
                "scan-001.pdf",
                b"invoice content",
                content_type="application/pdf",
            ),
        },
    )

    document = Document.objects.get(tenant=tenant)
    assert response.status_code == 302
    assert document.title == "scan-001"
    assert document.title_source == Document.TitleSource.FILENAME


@pytest.mark.django_db
def test_document_download_view_returns_stored_file(client):
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    space = CreateDocumentSpace(tenant=tenant, name="Rechnungen").execute()
    roles = EnsureDefaultTenantRoles(tenant=tenant).execute()
    user = get_user_model().objects.create_user(
        username="alice",
        password="secret",
    )
    TenantMembership.objects.create(
        tenant=tenant,
        user=user,
        role=roles["viewer"],
    )
    client.force_login(user)
    document, document_file = CreateDocumentFromUpload(
        tenant=tenant,
        title="Invoice 4711",
        space=space,
        file_obj=BytesIO(b"invoice content"),
        original_filename="invoice.pdf",
        content_type="application/pdf",
    ).execute()

    response = client.get(
        reverse(
            "documents:download",
            kwargs={"tenant_slug": tenant.slug, "file_id": document_file.id},
        )
    )

    assert document.title == "Invoice 4711"
    assert response.status_code == 200
    assert b"".join(response.streaming_content) == b"invoice content"


@pytest.mark.django_db
def test_document_detail_renders_pdf_preview(client):
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    space = CreateDocumentSpace(tenant=tenant, name="Rechnungen").execute()
    roles = EnsureDefaultTenantRoles(tenant=tenant).execute()
    user = get_user_model().objects.create_user(
        username="alice",
        password="secret",
    )
    TenantMembership.objects.create(
        tenant=tenant,
        user=user,
        role=roles["viewer"],
    )
    client.force_login(user)
    document, document_file = CreateDocumentFromUpload(
        tenant=tenant,
        title="Invoice 4711",
        space=space,
        file_obj=BytesIO(b"%PDF-1.4\n"),
        original_filename="invoice.pdf",
        content_type="application/pdf",
    ).execute()

    response = client.get(
        reverse(
            "documents:detail",
            kwargs={"tenant_slug": tenant.slug, "document_id": document.id},
        )
    )

    assert response.status_code == 200
    content = response.content.decode()
    assert "data-pdf-preview" in content
    assert "data-pdf-pages" in content
    assert "data-pdf-prev>" not in content
    assert "data-pdf-next>" not in content
    assert "data-review-assist-toggle" in content
    assert 'data-viewer-rotation="0"' in content
    assert "data-viewer-rotate-left" in content
    assert "data-viewer-rotate-right" in content
    assert "?inline=1" in content
    assert (
        reverse(
            "documents:download",
            kwargs={"tenant_slug": tenant.slug, "file_id": document_file.id},
        )
        in content
    )
    assert "Teilen" in content
    assert "Link kopieren" in content
    assert "Mail mit Link" in content
    assert response.context["document_share_url"].endswith(
        reverse(
            "documents:detail",
            kwargs={"tenant_slug": tenant.slug, "document_id": document.id},
        )
    )
    assert "back=" not in response.context["document_share_url"]
    assert "mailto:?subject=" in content


@pytest.mark.django_db
def test_document_detail_uses_saved_viewer_rotation(client):
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    space = CreateDocumentSpace(tenant=tenant, name="Rechnungen").execute()
    roles = EnsureDefaultTenantRoles(tenant=tenant).execute()
    user = get_user_model().objects.create_user(
        username="alice",
        password="secret",
    )
    TenantMembership.objects.create(
        tenant=tenant,
        user=user,
        role=roles["viewer"],
    )
    client.force_login(user)
    document, document_file = CreateDocumentFromUpload(
        tenant=tenant,
        title="Invoice 4711",
        space=space,
        file_obj=BytesIO(b"%PDF-1.4\n"),
        original_filename="invoice.pdf",
        content_type="application/pdf",
    ).execute()
    document_file.viewer_settings = {"rotation": 90}
    document_file.save(update_fields=["viewer_settings"])

    response = client.get(
        reverse(
            "documents:detail",
            kwargs={"tenant_slug": tenant.slug, "document_id": document.id},
        )
    )

    assert response.status_code == 200
    assert 'data-viewer-rotation="90"' in response.content.decode()


@pytest.mark.django_db
def test_document_detail_includes_saved_pdf_page_rotations(client):
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    space = CreateDocumentSpace(tenant=tenant, name="Rechnungen").execute()
    roles = EnsureDefaultTenantRoles(tenant=tenant).execute()
    user = get_user_model().objects.create_user(username="alice", password="secret")
    TenantMembership.objects.create(
        tenant=tenant,
        user=user,
        role=roles["viewer"],
    )
    client.force_login(user)
    document, document_file = CreateDocumentFromUpload(
        tenant=tenant,
        title="Invoice 4711",
        space=space,
        file_obj=BytesIO(b"%PDF-1.4\n"),
        original_filename="invoice.pdf",
        content_type="application/pdf",
    ).execute()
    document_file.viewer_settings = {"page_rotations": {"2": 90}}
    document_file.save(update_fields=["viewer_settings"])

    response = client.get(
        reverse(
            "documents:detail",
            kwargs={"tenant_slug": tenant.slug, "document_id": document.id},
        )
    )

    assert response.status_code == 200
    assert '"2": 90' in response.content.decode()


@pytest.mark.django_db
def test_document_file_viewer_settings_persist_rotation(client):
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    space = CreateDocumentSpace(tenant=tenant, name="Rechnungen").execute()
    roles = EnsureDefaultTenantRoles(tenant=tenant).execute()
    user = get_user_model().objects.create_user(
        username="alice",
        password="secret",
    )
    TenantMembership.objects.create(
        tenant=tenant,
        user=user,
        role=roles["viewer"],
    )
    client.force_login(user)
    _document, document_file = CreateDocumentFromUpload(
        tenant=tenant,
        title="Invoice 4711",
        space=space,
        file_obj=BytesIO(b"%PDF-1.4\n"),
        original_filename="invoice.pdf",
        content_type="application/pdf",
    ).execute()

    response = client.post(
        reverse(
            "documents:file_viewer_settings",
            kwargs={"tenant_slug": tenant.slug, "file_id": document_file.id},
        ),
        data='{"rotation": 450}',
        content_type="application/json",
    )

    assert response.status_code == 200
    assert response.json()["rotation"] == 90
    document_file.refresh_from_db()
    assert document_file.viewer_settings["rotation"] == 90

    response = client.post(
        reverse(
            "documents:file_viewer_settings",
            kwargs={"tenant_slug": tenant.slug, "file_id": document_file.id},
        ),
        data='{"rotation": 45}',
        content_type="application/json",
    )

    assert response.status_code == 400

    response = client.post(
        reverse(
            "documents:file_viewer_settings",
            kwargs={"tenant_slug": tenant.slug, "file_id": document_file.id},
        ),
        data='{"rotation": 270, "page_number": 2}',
        content_type="application/json",
    )

    assert response.status_code == 200
    assert response.json()["page_number"] == 2
    document_file.refresh_from_db()
    assert document_file.viewer_settings["rotation"] == 90
    assert document_file.viewer_settings["page_rotations"] == {"2": 270}


@pytest.mark.django_db
def test_document_detail_offers_native_share_with_original_attachment(client):
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    space = CreateDocumentSpace(tenant=tenant, name="Rechnungen").execute()
    roles = EnsureDefaultTenantRoles(tenant=tenant).execute()
    user = get_user_model().objects.create_user(
        username="alice",
        password="secret",
    )
    TenantMembership.objects.create(
        tenant=tenant,
        user=user,
        role=roles["viewer"],
    )
    document, document_file = CreateDocumentFromUpload(
        tenant=tenant,
        title="Invoice 4711",
        space=space,
        file_obj=BytesIO(b"invoice content"),
        original_filename="invoice.pdf",
        content_type="application/pdf",
    ).execute()
    client.force_login(user)

    detail_response = client.get(
        reverse(
            "documents:detail",
            kwargs={"tenant_slug": tenant.slug, "document_id": document.id},
        )
    )
    content = detail_response.content.decode()
    expected_file_url = (
        reverse(
            "documents:download",
            kwargs={"tenant_slug": tenant.slug, "file_id": document_file.id},
        )
        + "?inline=1"
    )
    assert "Über System teilen" in content
    assert "data-share-document-file" in content
    assert f'data-share-file-url="{expected_file_url}"' in content
    assert 'data-share-file-name="invoice.pdf"' in content
    assert 'data-share-file-type="application/pdf"' in content
    assert "Mail mit Anhang" not in content
    assert "share_attachment_email" not in content


@pytest.mark.django_db
def test_delivery_suggestions_respect_box_and_exact_numbers(client):
    from doksio.einvoices.zugferd import parse_invoice_xml

    tenant = Tenant.objects.create(name="Acme", slug="acme")
    box = CreateDocumentSpace(tenant=tenant, name="Lieferscheine").execute()
    other = CreateDocumentSpace(tenant=tenant, name="Rechnungen").execute()
    data = parse_invoice_xml("""
        <Invoice><ID>RE1</ID>
          <DespatchDocumentReference><ID>LS-42</ID></DespatchDocumentReference>
          <DespatchDocumentReference><ID>LS-43</ID></DespatchDocumentReference>
          <DespatchDocumentReference><ID>LS-42</ID></DespatchDocumentReference>
        </Invoice>
    """)
    assert data["delivery_references"] == ["LS-42", "LS-43"]
    invoice = Document.objects.create(
        tenant=tenant, space=other, title="Rechnung", einvoice_data=data
    )
    first = Document.objects.create(tenant=tenant, space=box, title="LS-42")
    second = Document.objects.create(tenant=tenant, space=box, title="LS-43")
    Document.objects.create(tenant=tenant, space=box, title="LS-420")
    Document.objects.create(tenant=tenant, space=other, title="LS-42")
    client.force_login(get_user_model().objects.create_superuser(username="admin"))
    url = reverse("documents:relation_picker_search", args=[tenant.slug, invoice.pk])
    response = client.get(url, {"space": box.pk}).json()
    assert response["delivery_references"] == ["LS-42", "LS-43"]
    assert {item["id"] for item in response["results"]} == {first.pk, second.pk}
    manual = client.get(url, {"space": box.pk, "q": "LS-420"}).json()
    assert manual["delivery_references"] == []


def test_cii_delivery_reference():
    from doksio.einvoices.zugferd import parse_invoice_xml

    data = parse_invoice_xml("""
        <CrossIndustryInvoice>
          <DespatchAdviceReferencedDocument>
            <IssuerAssignedID>12345</IssuerAssignedID>
          </DespatchAdviceReferencedDocument>
        </CrossIndustryInvoice>
    """)
    assert data["delivery_references"] == ["12345"]


@pytest.mark.django_db
def test_document_detail_can_link_related_document(client, monkeypatch):
    monkeypatch.setattr(
        "doksio.documents.thumbnails._render_thumbnail_bytes",
        lambda _document_file: b"thumbnail-bytes",
    )
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    space = CreateDocumentSpace(tenant=tenant, name="Rechnungen").execute()
    warehouse_space = CreateDocumentSpace(tenant=tenant, name="Wareneingang").execute()
    roles = EnsureDefaultTenantRoles(tenant=tenant).execute()
    user = get_user_model().objects.create_user(
        username="alice",
        password="secret",
    )
    TenantMembership.objects.create(
        tenant=tenant,
        user=user,
        role=roles["member"],
    )
    document, _document_file = CreateDocumentFromUpload(
        tenant=tenant,
        title="Rechnung",
        space=space,
        file_obj=BytesIO(b"invoice"),
        original_filename="rechnung.pdf",
        content_type="application/pdf",
    ).execute()
    related_document, _related_file = CreateDocumentFromUpload(
        tenant=tenant,
        title="Beleg",
        space=warehouse_space,
        file_obj=BytesIO(b"delivery note"),
        original_filename="beleg.pdf",
        content_type="application/pdf",
    ).execute()
    related_document.document_date = date(2026, 7, 23)
    related_document.save(update_fields=["document_date", "updated_at"])
    unrelated_document, _unrelated_file = CreateDocumentFromUpload(
        tenant=tenant,
        title="Sonstiges",
        space=space,
        file_obj=BytesIO(b"other document"),
        original_filename="sonstiges.pdf",
        content_type="application/pdf",
    ).execute()
    workflow_template = CreateWorkflowTemplate(
        tenant=tenant,
        name="Wareneingang",
        slug="wareneingang",
    ).execute()
    CreateWorkflowStep(
        template=workflow_template,
        name="Prüfen",
        step_type=WorkflowStep.StepType.TASK,
    ).execute()
    StartWorkflowForDocument(
        template=workflow_template,
        document=related_document,
    ).execute()
    client.force_login(user)

    response = client.post(
        reverse(
            "documents:detail",
            kwargs={"tenant_slug": tenant.slug, "document_id": document.id},
        ),
        {
            "action": "add_relation",
            "target_document_id": related_document.id,
        },
    )

    assert response.status_code == 302
    relation = DocumentRelation.objects.get(tenant=tenant)
    assert {relation.first_document_id, relation.second_document_id} == {
        document.id,
        related_document.id,
    }
    detail_response = client.get(
        reverse(
            "documents:detail",
            kwargs={"tenant_slug": tenant.slug, "document_id": document.id},
        )
    )
    content = detail_response.content.decode()
    assert "Verknüpfte Dokumente" in content
    assert "Beleg" in content
    assert "Dokument verknüpfen" in content
    assert "Verknüpfung hinzufügen" in content
    assert "data-document-relation-picker" in content
    assert "data-relation-picker-open" in content
    assert 'data-relation-submit disabled' in content
    assert 'id="documentRelationPickerModal"' not in content
    assert 'data-bs-target="#documentRelationPickerModal"' not in content
    assert 'data-bs-target="#documentRelationRemoveModal"' in content
    assert 'data-relation-remove-id="' in content
    assert "Die Dokumente selbst bleiben unverändert erhalten." in content
    assert "confirm('Diese Dokumentverknüpfung" not in content
    thumbnail = related_document.files.get(file_kind=DocumentFile.Kind.THUMBNAIL)
    assert (
        reverse(
            "documents:download",
            kwargs={"tenant_slug": tenant.slug, "file_id": thumbnail.id},
        )
        + "?inline=1"
    ) in content

    picker_response = client.get(
        reverse(
            "documents:relation_picker_search",
            kwargs={"tenant_slug": tenant.slug, "document_id": document.id},
        ),
        {
            "q": "",
            "space": warehouse_space.id,
            "workflow_status": "open",
        },
    )
    assert picker_response.status_code == 200
    results = picker_response.json()["results"]
    assert [item["id"] for item in results] == [related_document.id]
    assert results[0]["thumbnail_url"]
    assert results[0]["preview_url"] == (
        reverse(
            "documents:download",
            kwargs={"tenant_slug": tenant.slug, "file_id": _related_file.id},
        )
        + "?inline=1"
    )
    assert results[0]["preview_content_type"] == "application/pdf"
    assert results[0]["document_date"] == "23.07.2026"
    assert results[0]["workflow_open_count"] == 1
    assert unrelated_document.id not in [item["id"] for item in results]

    OcrJob.objects.create(
        tenant=tenant,
        document_file=_related_file,
        status=OcrJob.Status.SUCCEEDED,
        extracted_text="Lieferung mit Prüfcode KONTEXT4711 bestätigt",
    )
    RebuildDocumentSearchIndex(document=related_document).execute()
    fulltext_picker_response = client.get(
        reverse(
            "documents:relation_picker_search",
            kwargs={"tenant_slug": tenant.slug, "document_id": document.id},
        ),
        {"q": "KONTEXT4711"},
    )

    assert fulltext_picker_response.status_code == 200
    fulltext_results = fulltext_picker_response.json()["results"]
    assert [item["id"] for item in fulltext_results] == [related_document.id]
    assert fulltext_results[0]["search_match"]["source"] == "Volltext"
    assert "KONTEXT4711" in fulltext_results[0]["search_match"]["excerpt"]


@pytest.mark.django_db
def test_document_detail_relation_task_prefills_picker_filters(client):
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    invoice_space = CreateDocumentSpace(tenant=tenant, name="Rechnungen").execute()
    delivery_space = CreateDocumentSpace(tenant=tenant, name="Lieferscheine").execute()
    roles = EnsureDefaultTenantRoles(tenant=tenant).execute()
    user = get_user_model().objects.create_user(
        username="alice",
        password="secret",
    )
    TenantMembership.objects.create(
        tenant=tenant,
        user=user,
        role=roles["member"],
    )
    document, _document_file = CreateDocumentFromUpload(
        tenant=tenant,
        title="Rechnung",
        space=invoice_space,
        file_obj=BytesIO(b"invoice"),
        original_filename="rechnung.pdf",
        content_type="application/pdf",
    ).execute()
    template = CreateWorkflowTemplate(
        tenant=tenant,
        name="Rechnungsprüfung",
        slug="rechnung",
    ).execute()
    CreateWorkflowStep(
        template=template,
        name="Lieferschein verknüpfen",
        step_type=WorkflowStep.StepType.REQUIRE_DOCUMENT_RELATION,
        assigned_role=roles["member"],
        required_related_document_spaces=[delivery_space],
        relation_picker_default_document_space=delivery_space,
        relation_picker_default_workflow_status=(
            WorkflowStep.RelationPickerWorkflowStatus.COMPLETED
        ),
        relation_picker_default_include_child_spaces=True,
        relation_picker_filters_editable=False,
    ).execute()
    StartWorkflowForDocument(template=template, document=document).execute()
    client.force_login(user)

    response = client.get(
        reverse(
            "documents:detail",
            kwargs={"tenant_slug": tenant.slug, "document_id": document.id},
        )
    )
    content = response.content.decode()

    assert response.status_code == 200
    assert "Dokumentverknüpfung erforderlich" in content
    assert f'data-relation-default-space="{delivery_space.id}"' in content
    assert 'data-relation-default-workflow-status="completed"' in content
    assert 'data-relation-default-include-children="1"' in content
    assert 'data-relation-filters-editable="0"' in content


@pytest.mark.django_db
def test_document_detail_links_to_split_view_for_pdf_with_permission(client):
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    space = CreateDocumentSpace(tenant=tenant, name="Rechnungen").execute()
    roles = EnsureDefaultTenantRoles(tenant=tenant).execute()
    user = get_user_model().objects.create_user(
        username="alice",
        password="secret",
    )
    TenantMembership.objects.create(
        tenant=tenant,
        user=user,
        role=roles["member"],
    )
    document, _document_file = CreateDocumentFromUpload(
        tenant=tenant,
        title="Stapelscan",
        space=space,
        file_obj=BytesIO(_sample_pdf_bytes(3)),
        original_filename="stapelscan.pdf",
        content_type="application/pdf",
        created_by=user,
    ).execute()
    client.force_login(user)

    response = client.get(
        reverse(
            "documents:detail",
            kwargs={"tenant_slug": tenant.slug, "document_id": document.id},
        )
    )

    assert response.status_code == 200
    assert "Dokument aufteilen" in response.content.decode()
    assert (
        reverse(
            "documents:split",
            kwargs={"tenant_slug": tenant.slug, "document_id": document.id},
        )
        in response.content.decode()
    )

    split_response = client.get(
        reverse(
            "documents:split",
            kwargs={"tenant_slug": tenant.slug, "document_id": document.id},
        )
    )
    split_content = split_response.content.decode()
    assert split_response.status_code == 200
    assert "Seitenraster" in split_content
    assert "data-document-split" in split_content
    assert "Originaldokument behalten" in split_content
    assert "data-page-preview-canvas" in split_content
    assert "Vorschau von Seite" in split_content
    assert split_response.context["form"]["original_handling"].value() == "delete"


@pytest.mark.django_db
def test_document_split_creates_new_pdf_documents(client):
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    invoices = CreateDocumentSpace(tenant=tenant, name="Rechnungen").execute()
    personnel = CreateDocumentSpace(tenant=tenant, name="Personal").execute()
    roles = EnsureDefaultTenantRoles(tenant=tenant).execute()
    user = get_user_model().objects.create_user(
        username="alice",
        password="secret",
    )
    TenantMembership.objects.create(
        tenant=tenant,
        user=user,
        role=roles["member"],
    )
    source_document, _source_file = CreateDocumentFromUpload(
        tenant=tenant,
        title="Stapelscan",
        space=invoices,
        file_obj=BytesIO(_sample_pdf_bytes(3)),
        original_filename="stapelscan.pdf",
        content_type="application/pdf",
        document_date=date(2026, 7, 20),
        created_by=user,
    ).execute()
    client.force_login(user)

    response = client.post(
        reverse(
            "documents:split",
            kwargs={"tenant_slug": tenant.slug, "document_id": source_document.id},
        ),
        {
            "split_payload": json.dumps(
                [
                    {
                        "start_page": 1,
                        "end_page": 1,
                        "title": "Rechnung",
                        "target_space_id": invoices.id,
                    },
                    {
                        "start_page": 2,
                        "end_page": 3,
                        "title": "Personalakte",
                        "target_space_id": personnel.id,
                    },
                ]
            ),
            "original_handling": "keep",
        },
    )

    assert response.status_code == 302
    created_documents = list(
        Document.objects.filter(tenant=tenant)
        .exclude(id=source_document.id)
        .order_by("id")
    )
    assert [document.title for document in created_documents] == [
        "Rechnung",
        "Personalakte",
    ]
    assert [document.space for document in created_documents] == [invoices, personnel]
    assert [document.document_date for document in created_documents] == [
        date(2026, 7, 20),
        date(2026, 7, 20),
    ]
    created_files = [
        document.files.get(file_kind=DocumentFile.Kind.ORIGINAL)
        for document in created_documents
    ]
    assert [pdf_page_count(document_file) for document_file in created_files] == [1, 2]
    source_document.refresh_from_db()
    assert source_document.status == Document.Status.ACTIVE
    assert AuditEvent.objects.filter(
        event_type="document.split",
        object_id=str(source_document.id),
        data__keep_original=True,
    ).exists()


@pytest.mark.django_db
def test_document_split_can_delete_original_after_success(client):
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    space = CreateDocumentSpace(tenant=tenant, name="Rechnungen").execute()
    roles = EnsureDefaultTenantRoles(tenant=tenant).execute()
    user = get_user_model().objects.create_user(
        username="alice",
        password="secret",
    )
    TenantMembership.objects.create(
        tenant=tenant,
        user=user,
        role=roles["member"],
    )
    source_document, _source_file = CreateDocumentFromUpload(
        tenant=tenant,
        title="Stapelscan",
        space=space,
        file_obj=BytesIO(_sample_pdf_bytes(2)),
        original_filename="stapelscan.pdf",
        content_type="application/pdf",
        created_by=user,
    ).execute()
    client.force_login(user)

    response = client.post(
        reverse(
            "documents:split",
            kwargs={"tenant_slug": tenant.slug, "document_id": source_document.id},
        ),
        {
            "split_payload": json.dumps(
                [
                    {
                        "start_page": 1,
                        "end_page": 1,
                        "target_space_id": space.id,
                    },
                    {
                        "start_page": 2,
                        "end_page": 2,
                        "target_space_id": space.id,
                    },
                ]
            ),
            "original_handling": "delete",
        },
    )

    assert response.status_code == 302
    source_document.refresh_from_db()
    assert source_document.status == Document.Status.DELETED
    assert source_document.deleted_reason == "Aufgeteilt"
    split_documents = Document.objects.filter(tenant=tenant).exclude(
        id=source_document.id
    )
    assert split_documents.count() == 2
    assert all(
        document.title_source == Document.TitleSource.FILENAME
        for document in split_documents
    )


@pytest.mark.django_db
def test_document_merge_view_and_merge_pdf_documents(client):
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    source_space = CreateDocumentSpace(tenant=tenant, name="Eingang").execute()
    target_space = CreateDocumentSpace(tenant=tenant, name="Archiv").execute()
    roles = EnsureDefaultTenantRoles(tenant=tenant).execute()
    user = get_user_model().objects.create_user(username="alice", password="secret")
    TenantMembership.objects.create(
        tenant=tenant,
        user=user,
        role=roles["member"],
    )
    first_document, _first_file = CreateDocumentFromUpload(
        tenant=tenant,
        title="Teil eins",
        space=source_space,
        file_obj=BytesIO(_sample_pdf_bytes(1)),
        original_filename="teil-eins.pdf",
        content_type="application/pdf",
        document_date=date(2026, 8, 10),
        created_by=user,
    ).execute()
    second_document, _second_file = CreateDocumentFromUpload(
        tenant=tenant,
        title="Teil zwei",
        space=source_space,
        file_obj=BytesIO(_sample_pdf_bytes(2)),
        original_filename="teil-zwei.pdf",
        content_type="application/pdf",
        created_by=user,
    ).execute()
    third_document, _third_file = CreateDocumentFromUpload(
        tenant=tenant,
        title="Alpha-Anhang",
        space=source_space,
        file_obj=BytesIO(_sample_pdf_bytes(3)),
        original_filename="alpha-anhang.pdf",
        content_type="application/pdf",
        created_by=user,
    ).execute()
    client.force_login(user)

    detail_response = client.get(
        reverse(
            "documents:detail",
            kwargs={"tenant_slug": tenant.slug, "document_id": first_document.id},
        )
    )
    assert "Dokumente zusammenführen" in detail_response.content.decode()

    merge_url = reverse(
        "documents:merge",
        kwargs={"tenant_slug": tenant.slug, "document_id": first_document.id},
    )
    merge_response = client.get(merge_url)
    merge_content = merge_response.content.decode()
    assert merge_response.status_code == 200
    assert "data-document-merge" in merge_content
    assert "Seiten anordnen" in merge_content
    assert (
        f'<option value="{source_space.id}" selected>{source_space.path}</option>'
        in merge_content
    )
    assert (
        '<option value="created_desc" selected>Neueste zuerst</option>'
        in merge_content
    )
    assert merge_response.context["form"]["original_handling"].value() == "delete"

    picker_url = reverse(
        "documents:relation_picker_search",
        kwargs={"tenant_slug": tenant.slug, "document_id": first_document.id},
    )
    newest_results = client.get(
        picker_url,
        {"space": source_space.id, "pdf_only": "1"},
    ).json()["results"]
    assert [item["id"] for item in newest_results[:2]] == [
        third_document.id,
        second_document.id,
    ]
    title_results = client.get(
        picker_url,
        {"space": source_space.id, "pdf_only": "1", "sort": "title_desc"},
    ).json()["results"]
    assert [item["id"] for item in title_results[:2]] == [
        second_document.id,
        third_document.id,
    ]

    response = client.post(
        merge_url,
        {
            "source_document_ids": json.dumps(
                [first_document.id, second_document.id]
            ),
            "page_order": json.dumps(
                [
                    {"document_id": second_document.id, "page_number": 2},
                    {"document_id": first_document.id, "page_number": 1},
                    {"document_id": second_document.id, "page_number": 1},
                ]
            ),
            "title": "Gesamtdokument",
            "target_space": target_space.id,
            "original_handling": "delete",
        },
    )

    assert response.status_code == 302
    merged_document = Document.objects.get(title="Gesamtdokument")
    assert merged_document.space == target_space
    assert merged_document.document_date == date(2026, 8, 10)
    assert pdf_page_count(
        merged_document.files.get(file_kind=DocumentFile.Kind.ORIGINAL)
    ) == 3
    first_document.refresh_from_db()
    second_document.refresh_from_db()
    assert first_document.status == Document.Status.DELETED
    assert second_document.status == Document.Status.DELETED
    assert first_document.deleted_reason == "Zusammengeführt"
    assert AuditEvent.objects.filter(
        event_type="document.merge",
        object_id=str(merged_document.id),
        data__delete_sources=True,
    ).exists()


@pytest.mark.django_db
def test_document_merge_combines_pdf_and_image_as_pdf(client):
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    space = CreateDocumentSpace(tenant=tenant, name="Eingang").execute()
    roles = EnsureDefaultTenantRoles(tenant=tenant).execute()
    user = get_user_model().objects.create_user(username="alice", password="secret")
    TenantMembership.objects.create(
        tenant=tenant,
        user=user,
        role=roles["member"],
    )
    pdf_document, _pdf_file = CreateDocumentFromUpload(
        tenant=tenant,
        title="PDF-Seite",
        space=space,
        file_obj=BytesIO(_sample_pdf_bytes(1)),
        original_filename="seite.pdf",
        content_type="application/pdf",
        created_by=user,
    ).execute()
    image_document, _image_file = CreateDocumentFromUpload(
        tenant=tenant,
        title="Bildseite",
        space=space,
        file_obj=BytesIO(_sample_png_bytes()),
        original_filename="seite.png",
        content_type="image/png",
        created_by=user,
        auto_start_ocr=False,
    ).execute()
    client.force_login(user)

    image_detail = client.get(
        reverse(
            "documents:detail",
            kwargs={"tenant_slug": tenant.slug, "document_id": image_document.id},
        )
    )
    assert image_detail.status_code == 200
    assert "Dokumente zusammenführen" in image_detail.content.decode()

    merge_url = reverse(
        "documents:merge",
        kwargs={"tenant_slug": tenant.slug, "document_id": pdf_document.id},
    )
    picker_response = client.get(
        reverse(
            "documents:relation_picker_search",
            kwargs={"tenant_slug": tenant.slug, "document_id": pdf_document.id},
        ),
        {"space": space.id, "mergeable_only": "1"},
    )
    assert [item["id"] for item in picker_response.json()["results"]] == [
        image_document.id
    ]
    assert picker_response.json()["results"][0]["preview_content_type"] == "image/png"

    response = client.post(
        merge_url,
        {
            "source_document_ids": json.dumps(
                [pdf_document.id, image_document.id]
            ),
            "page_order": json.dumps(
                [
                    {"document_id": pdf_document.id, "page_number": 1},
                    {"document_id": image_document.id, "page_number": 1},
                ]
            ),
            "title": "PDF mit Bildseite",
            "target_space": space.id,
            "original_handling": "keep",
        },
    )

    assert response.status_code == 302
    merged_document = Document.objects.get(title="PDF mit Bildseite")
    merged_file = merged_document.files.get(file_kind=DocumentFile.Kind.ORIGINAL)
    assert merged_file.content_type == "application/pdf"
    assert pdf_page_count(merged_file) == 2
    assert Document.objects.filter(
        id__in=[pdf_document.id, image_document.id],
        status=Document.Status.ACTIVE,
    ).count() == 2


@pytest.mark.django_db
def test_document_detail_shows_review_assist_without_document_box_setting(client):
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    space = CreateDocumentSpace(
        tenant=tenant,
        name="Rechnungen",
    ).execute()
    roles = EnsureDefaultTenantRoles(tenant=tenant).execute()
    user = get_user_model().objects.create_user(
        username="alice",
        password="secret",
    )
    TenantMembership.objects.create(
        tenant=tenant,
        user=user,
        role=roles["viewer"],
    )
    client.force_login(user)
    document, _document_file = CreateDocumentFromUpload(
        tenant=tenant,
        title="Invoice 4711",
        space=space,
        file_obj=BytesIO(b"%PDF-1.4\n"),
        original_filename="invoice.pdf",
        content_type="application/pdf",
    ).execute()

    response = client.get(
        reverse(
            "documents:detail",
            kwargs={"tenant_slug": tenant.slug, "document_id": document.id},
        )
    )

    assert response.status_code == 200
    content = response.content.decode()
    assert "Prüfhilfe" in content
    assert "data-review-assist-toggle" in content
    assert "data-advanced-review-assist" not in content


@pytest.mark.django_db
def test_document_review_markers_are_shared_and_persistent(client):
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    space = CreateDocumentSpace(
        tenant=tenant,
        name="Rechnungen",
        advanced_review_assist_enabled=True,
    ).execute()
    roles = EnsureDefaultTenantRoles(tenant=tenant).execute()
    first_user = get_user_model().objects.create_user(
        username="alice",
        password="secret",
    )
    second_user = get_user_model().objects.create_user(
        username="bob",
        password="secret",
    )
    for user in (first_user, second_user):
        TenantMembership.objects.create(
            tenant=tenant,
            user=user,
            role=roles["viewer"],
        )
    document, _document_file = CreateDocumentFromUpload(
        tenant=tenant,
        title="Invoice 4711",
        space=space,
        file_obj=BytesIO(b"%PDF-1.4\n"),
        original_filename="invoice.pdf",
        content_type="application/pdf",
    ).execute()
    create_url = reverse(
        "documents:review_marker_create",
        kwargs={"tenant_slug": tenant.slug, "document_id": document.id},
    )
    client.force_login(first_user)

    create_response = client.post(
        create_url,
        data=json.dumps(
            {
                "symbol": "exclamation",
                "page_number": 2,
                "x": 0.25,
                "y": 0.75,
                "size": 0.055,
            }
        ),
        content_type="application/json",
    )

    assert create_response.status_code == 201
    marker = DocumentReviewMarker.objects.get(document=document)
    assert marker.created_by == first_user
    assert marker.symbol == DocumentReviewMarker.Symbol.EXCLAMATION

    detail_response = client.get(
        reverse(
            "documents:detail",
            kwargs={"tenant_slug": tenant.slug, "document_id": document.id},
        )
    )
    detail_content = detail_response.content.decode()
    assert detail_response.status_code == 200
    assert "data-advanced-review-assist" in detail_content
    assert "data-advanced-review-toggle" not in detail_content
    assert 'aria-label="Prüfmarkierung auswählen"' in detail_content
    assert 'data-review-symbol="check"' in detail_content
    assert 'aria-label="Grüner Haken"' in detail_content
    assert "Schwarzer Haken" not in detail_content
    assert "document-review-swatch-check active" not in detail_content
    assert "Symbol verkleinern" in detail_content
    assert "Symbol vergrößern" in detail_content
    assert f'"id": {marker.id}' in detail_content
    assert '"symbol": "exclamation"' in detail_content

    client.force_login(second_user)
    delete_response = client.post(
        reverse(
            "documents:review_marker_delete",
            kwargs={
                "tenant_slug": tenant.slug,
                "document_id": document.id,
                "marker_id": marker.id,
            },
        )
    )

    assert delete_response.status_code == 200
    assert not DocumentReviewMarker.objects.filter(id=marker.id).exists()


@pytest.mark.django_db
def test_document_review_marker_endpoint_requires_enabled_box(client):
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    space = CreateDocumentSpace(tenant=tenant, name="Rechnungen").execute()
    roles = EnsureDefaultTenantRoles(tenant=tenant).execute()
    user = get_user_model().objects.create_user(
        username="alice",
        password="secret",
    )
    TenantMembership.objects.create(
        tenant=tenant,
        user=user,
        role=roles["viewer"],
    )
    document = Document.objects.create(
        tenant=tenant,
        space=space,
        title="Invoice 4711",
        created_by=user,
    )
    client.force_login(user)

    response = client.post(
        reverse(
            "documents:review_marker_create",
            kwargs={"tenant_slug": tenant.slug, "document_id": document.id},
        ),
        data=json.dumps(
            {
                "symbol": "check",
                "page_number": 1,
                "x": 0.5,
                "y": 0.5,
                "size": 0.045,
            }
        ),
        content_type="application/json",
    )

    assert response.status_code == 409
    assert not DocumentReviewMarker.objects.exists()


@pytest.mark.django_db
def test_document_detail_shows_preview_fulltext_collapsed(client):
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    space = CreateDocumentSpace(tenant=tenant, name="Rechnungen").execute()
    roles = EnsureDefaultTenantRoles(tenant=tenant).execute()
    user = get_user_model().objects.create_user(
        username="alice",
        password="secret",
    )
    TenantMembership.objects.create(
        tenant=tenant,
        user=user,
        role=roles["viewer"],
    )
    client.force_login(user)
    document, document_file = CreateDocumentFromUpload(
        tenant=tenant,
        title="Invoice 4711",
        space=space,
        file_obj=BytesIO(b"%PDF-1.4\n"),
        original_filename="invoice.pdf",
        content_type="application/pdf",
    ).execute()
    OcrJob.objects.create(
        tenant=tenant,
        document_file=document_file,
        status=OcrJob.Status.SUCCEEDED,
        extracted_text="Erkannter Volltext\nZeile zwei",
    )

    response = client.get(
        reverse(
            "documents:detail",
            kwargs={"tenant_slug": tenant.slug, "document_id": document.id},
        )
    )

    assert response.status_code == 200
    content = response.content.decode()
    assert "<summary>" in content
    assert "Volltext" in content
    assert "Erkannter Volltext" in content
    assert content.index("document-preview-stage") < content.index("document-fulltext")


@pytest.mark.django_db
def test_document_detail_shows_einvoice_tab(client):
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    space = CreateDocumentSpace(tenant=tenant, name="Rechnungen").execute()
    roles = EnsureDefaultTenantRoles(tenant=tenant).execute()
    user = get_user_model().objects.create_user(
        username="alice",
        password="secret",
    )
    TenantMembership.objects.create(
        tenant=tenant,
        user=user,
        role=roles["viewer"],
    )
    client.force_login(user)
    document, _document_file = CreateDocumentFromUpload(
        tenant=tenant,
        title="Invoice 4711",
        space=space,
        file_obj=BytesIO(_zugferd_pdf_bytes()),
        original_filename="invoice.pdf",
        content_type="application/pdf",
        auto_start_ocr=False,
    ).execute()

    response = client.get(
        reverse(
            "documents:detail",
            kwargs={"tenant_slug": tenant.slug, "document_id": document.id},
        )
    )

    assert response.status_code == 200
    content = response.content.decode()
    assert "eRechnung" in content
    assert 'data-bs-target="#pdf-pane"' in content
    assert 'data-bs-target="#invoice-pane"' in content
    assert "Daten erkannt" not in content
    url = reverse("documents:einvoice", args=[tenant.slug, document.id])
    assert url in content
    content = client.get(url).content.decode()
    assert "Apfelsaft" in content
    assert "12 ST" in content
    document.einvoice_data.pop("lines")
    document.save(update_fields=["einvoice_data"])
    assert "Apfelsaft" in client.get(url).content.decode()
    assert "Rechnungsnummer" in content
    assert "RE-4711" in content
    assert "Muster GmbH" in content
    assert "Umsätze nach Steuer" in content
    assert "7.00 %" in content
    assert "07.07.2026" in content
    assert "107.00" in content
    assert "238.00" in content
    assert content.index("Empfänger") < content.index("Rechnungssteller")
    assert content.index("Rechnungsdatum") < content.index("Apfelsaft")
    assert "19.00 %" in content
    assert "urn:factur-x.eu:1p0:basic" not in content
    assert "Quelldatei" not in content

    from unittest.mock import patch

    from doksio.einvoices.models import Invoice
    from doksio.einvoices.tasks import index_batch

    original_xml = bytes(Invoice.objects.get(document=document).xml)
    Invoice.objects.filter(document=document).delete()
    assert "Apfelsaft" in client.get(url).content.decode()
    assert bytes(Invoice.objects.get(document=document).xml) == original_xml
    Invoice.objects.filter(document=document).delete()
    with patch("doksio.einvoices.tasks.refresh_statistics.delay"):
        index_batch(tenant.pk)
    restored = Invoice.objects.get(document=document)
    assert bytes(restored.xml) == original_xml
    assert restored.position_set.filter(name="Apfelsaft").exists()


@pytest.mark.django_db
def test_document_detail_renders_image_preview(client):
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    space = CreateDocumentSpace(tenant=tenant, name="Belege").execute()
    roles = EnsureDefaultTenantRoles(tenant=tenant).execute()
    user = get_user_model().objects.create_user(
        username="alice",
        password="secret",
    )
    TenantMembership.objects.create(
        tenant=tenant,
        user=user,
        role=roles["viewer"],
    )
    client.force_login(user)
    document, document_file = CreateDocumentFromUpload(
        tenant=tenant,
        title="Foto",
        space=space,
        file_obj=BytesIO(b"image content"),
        original_filename="foto.png",
        content_type="image/png",
    ).execute()

    response = client.get(
        reverse(
            "documents:detail",
            kwargs={"tenant_slug": tenant.slug, "document_id": document.id},
        )
    )

    assert response.status_code == 200
    content = response.content.decode()
    assert "data-pdf-preview" not in content
    assert "data-image-preview" in content
    assert "data-image-fit" in content
    assert "data-image-zoom-in" in content
    assert "data-image-zoom-out" in content
    assert "document-preview-image" in content
    assert "js/document-preview.js" in content
    assert (
        reverse(
            "documents:download",
            kwargs={"tenant_slug": tenant.slug, "file_id": document_file.id},
        )
        in content
    )
    assert "?inline=1" in content


@pytest.mark.django_db
def test_document_file_download_can_render_inline(client):
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    space = CreateDocumentSpace(tenant=tenant, name="Belege").execute()
    roles = EnsureDefaultTenantRoles(tenant=tenant).execute()
    user = get_user_model().objects.create_user(
        username="alice",
        password="secret",
    )
    TenantMembership.objects.create(
        tenant=tenant,
        user=user,
        role=roles["viewer"],
    )
    client.force_login(user)
    _document, document_file = CreateDocumentFromUpload(
        tenant=tenant,
        title="Foto",
        space=space,
        file_obj=BytesIO(b"image content"),
        original_filename="foto.png",
        content_type="image/png",
    ).execute()

    response = client.get(
        reverse(
            "documents:download",
            kwargs={"tenant_slug": tenant.slug, "file_id": document_file.id},
        ),
        {"inline": "1"},
    )

    assert response.status_code == 200
    assert response.headers["Content-Type"] == "image/png"
    assert "attachment" not in response.headers.get("Content-Disposition", "")


@pytest.mark.django_db
def test_document_detail_falls_back_without_preview(client):
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    space = CreateDocumentSpace(tenant=tenant, name="Rechnungen").execute()
    roles = EnsureDefaultTenantRoles(tenant=tenant).execute()
    user = get_user_model().objects.create_user(
        username="alice",
        password="secret",
    )
    TenantMembership.objects.create(
        tenant=tenant,
        user=user,
        role=roles["viewer"],
    )
    client.force_login(user)
    document, _document_file = CreateDocumentFromUpload(
        tenant=tenant,
        title="Note",
        space=space,
        file_obj=BytesIO(b"plain text"),
        original_filename="note.txt",
        content_type="text/plain",
    ).execute()

    response = client.get(
        reverse(
            "documents:detail",
            kwargs={"tenant_slug": tenant.slug, "document_id": document.id},
        )
    )

    assert response.status_code == 200
    content = response.content.decode()
    assert "data-pdf-preview" not in content
    assert "Keine Live-Vorschau verfügbar" in content


@pytest.mark.django_db
def test_add_document_comment_creates_comment_and_audit_event():
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    space = CreateDocumentSpace(tenant=tenant, name="Rechnungen").execute()
    user = get_user_model().objects.create_user(username="alice")
    document, _document_file = CreateDocumentFromUpload(
        tenant=tenant,
        title="Invoice 4711",
        space=space,
        file_obj=BytesIO(b"invoice content"),
        original_filename="invoice.pdf",
        content_type="application/pdf",
        created_by=user,
    ).execute()

    comment = AddDocumentComment(
        document=document,
        body="Bitte prüfen.",
        actor=user,
    ).execute()

    assert comment.document == document
    assert comment.body == "Bitte prüfen."
    assert comment.created_by == user
    assert AuditEvent.objects.filter(event_type="document_comment.created").exists()


@pytest.mark.django_db
def test_add_document_comment_mentions_tenant_user_and_notifies():
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    space = CreateDocumentSpace(tenant=tenant, name="Rechnungen").execute()
    roles = EnsureDefaultTenantRoles(tenant=tenant).execute()
    author = get_user_model().objects.create_user(username="alice")
    mentioned_user = get_user_model().objects.create_user(username="bob")
    other_tenant_user = get_user_model().objects.create_user(username="charlie")
    other_tenant = Tenant.objects.create(name="Other GmbH", slug="other")
    other_role = EnsureDefaultTenantRoles(tenant=other_tenant).execute()["member"]

    TenantMembership.objects.create(
        tenant=tenant,
        user=author,
        role=roles["member"],
    )
    TenantMembership.objects.create(
        tenant=tenant,
        user=mentioned_user,
        role=roles["member"],
    )
    TenantMembership.objects.create(
        tenant=other_tenant,
        user=other_tenant_user,
        role=other_role,
    )
    document, _document_file = CreateDocumentFromUpload(
        tenant=tenant,
        title="Invoice 4711",
        space=space,
        file_obj=BytesIO(b"invoice content"),
        original_filename="invoice.pdf",
        content_type="application/pdf",
        created_by=author,
    ).execute()

    comment = AddDocumentComment(
        document=document,
        body="Bitte @bob prüfen, nicht @charlie oder @alice.",
        actor=author,
    ).execute()

    assert list(comment.mentioned_users.all()) == [mentioned_user]
    notification = Notification.objects.get(recipient=mentioned_user)
    assert notification.notification_type == Notification.Type.DOCUMENT_COMMENT_MENTION
    assert notification.document == document
    assert notification.document_comment == comment
    assert not Notification.objects.filter(recipient=author).exists()
    assert not Notification.objects.filter(recipient=other_tenant_user).exists()


@pytest.mark.django_db
def test_add_document_comment_mentions_public_role_and_notifies_members():
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    space = CreateDocumentSpace(tenant=tenant, name="Rechnungen").execute()
    roles = EnsureDefaultTenantRoles(tenant=tenant).execute()
    public_role = roles["member"]
    public_role.is_public_group = True
    public_role.save(update_fields=["is_public_group", "updated_at"])
    author = get_user_model().objects.create_user(username="alice")
    first_member = get_user_model().objects.create_user(username="bob")
    second_member = get_user_model().objects.create_user(username="charlie")
    for user in (author, first_member, second_member):
        TenantMembership.objects.create(tenant=tenant, user=user, role=public_role)
    document, _document_file = CreateDocumentFromUpload(
        tenant=tenant,
        title="Invoice 4711",
        space=space,
        file_obj=BytesIO(b"invoice content"),
        original_filename="invoice.pdf",
        content_type="application/pdf",
        created_by=author,
    ).execute()

    comment = AddDocumentComment(
        document=document,
        body=f"Bitte @gruppe.{public_role.slug} prüfen.",
        actor=author,
    ).execute()

    assert list(comment.mentioned_roles.all()) == [public_role]
    assert set(comment.mentioned_users.all()) == {first_member, second_member}
    assert set(
        Notification.objects.filter(document_comment=comment).values_list(
            "recipient__username",
            flat=True,
        )
    ) == {"bob", "charlie"}
    assert "document-comment-mention" in comment_body_with_mentions(comment)


@pytest.mark.django_db
def test_previously_mentioned_user_is_notified_about_later_comments():
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    space = CreateDocumentSpace(tenant=tenant, name="Rechnungen").execute()
    roles = EnsureDefaultTenantRoles(tenant=tenant).execute()
    author = get_user_model().objects.create_user(username="alice")
    mentioned_user = get_user_model().objects.create_user(username="bob")
    unrelated_user = get_user_model().objects.create_user(username="charlie")
    for user in (author, mentioned_user, unrelated_user):
        TenantMembership.objects.create(
            tenant=tenant,
            user=user,
            role=roles["member"],
        )
    document, _document_file = CreateDocumentFromUpload(
        tenant=tenant,
        title="Invoice 4711",
        space=space,
        file_obj=BytesIO(b"invoice content"),
        original_filename="invoice.pdf",
        content_type="application/pdf",
        created_by=author,
    ).execute()
    first_comment = AddDocumentComment(
        document=document,
        body="Bitte @bob prüfen.",
        actor=author,
    ).execute()
    second_comment = AddDocumentComment(
        document=document,
        body="Hier ist noch eine Ergänzung.",
        actor=author,
    ).execute()

    notifications = list(
        Notification.objects.filter(recipient=mentioned_user).order_by("created_at")
    )
    assert len(notifications) == 2
    assert notifications[0].document_comment == first_comment
    assert notifications[0].title == "Du wurdest erwähnt"
    assert notifications[1].document_comment == second_comment
    assert notifications[1].title == "Neuer Kommentar"
    assert "zuvor erwähnt" in notifications[1].body
    assert not Notification.objects.filter(recipient=unrelated_user).exists()

    AddDocumentComment(
        document=document,
        body="Ich antworte selbst.",
        actor=mentioned_user,
    ).execute()
    assert Notification.objects.filter(recipient=mentioned_user).count() == 2


@pytest.mark.django_db
def test_add_document_comment_respects_disabled_mention_notifications():
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    space = CreateDocumentSpace(tenant=tenant, name="Rechnungen").execute()
    roles = EnsureDefaultTenantRoles(tenant=tenant).execute()
    author = get_user_model().objects.create_user(username="alice")
    mentioned_user = get_user_model().objects.create_user(username="bob")
    UserProfile.objects.create(
        user=mentioned_user,
        notifications_enabled=True,
        mention_notifications_enabled=False,
    )
    TenantMembership.objects.create(
        tenant=tenant,
        user=author,
        role=roles["member"],
    )
    TenantMembership.objects.create(
        tenant=tenant,
        user=mentioned_user,
        role=roles["member"],
    )
    document, _document_file = CreateDocumentFromUpload(
        tenant=tenant,
        title="Invoice 4711",
        space=space,
        file_obj=BytesIO(b"invoice content"),
        original_filename="invoice.pdf",
        content_type="application/pdf",
        created_by=author,
    ).execute()

    comment = AddDocumentComment(
        document=document,
        body="Bitte @bob prüfen.",
        actor=author,
    ).execute()

    assert list(comment.mentioned_users.all()) == [mentioned_user]
    assert not Notification.objects.filter(recipient=mentioned_user).exists()


@pytest.mark.django_db
def test_add_document_comment_can_send_mention_email_without_in_app_notification(
    monkeypatch,
    django_capture_on_commit_callbacks,
):
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    space = CreateDocumentSpace(tenant=tenant, name="Rechnungen").execute()
    roles = EnsureDefaultTenantRoles(tenant=tenant).execute()
    author = get_user_model().objects.create_user(username="alice")
    mentioned_user = get_user_model().objects.create_user(
        username="bob",
        email="bob@example.test",
    )
    UserProfile.objects.create(
        user=mentioned_user,
        notification_preferences={
            "workflow_started": {"in_app": False, "email": False},
            "workflow_task_created": {"in_app": False, "email": False},
            "document_comment_mention": {"in_app": False, "email": True},
            "import_failed": {"in_app": False, "email": False},
        },
    )
    TenantSmtpSettings.objects.create(
        tenant=tenant,
        host="smtp.example.test",
        port=587,
        security=TenantSmtpSettings.Security.STARTTLS,
        username="mailer@example.test",
        password="secret",
        from_email="doksio@example.test",
        from_name="Doksio",
        is_active=True,
    )
    TenantMembership.objects.create(
        tenant=tenant,
        user=author,
        role=roles["member"],
    )
    TenantMembership.objects.create(
        tenant=tenant,
        user=mentioned_user,
        role=roles["member"],
    )
    document, _document_file = CreateDocumentFromUpload(
        tenant=tenant,
        title="Invoice 4711",
        space=space,
        file_obj=BytesIO(b"invoice content"),
        original_filename="invoice.pdf",
        content_type="application/pdf",
        created_by=author,
    ).execute()
    sent_messages = []

    def fake_send(message):
        sent_messages.append(message)
        return 1

    monkeypatch.setattr(
        "doksio.accounts.services.EmailMultiAlternatives.send",
        fake_send,
    )

    with django_capture_on_commit_callbacks(execute=True):
        comment = AddDocumentComment(
            document=document,
            body="Bitte @bob prüfen.",
            actor=author,
        ).execute()

    assert list(comment.mentioned_users.all()) == [mentioned_user]
    assert not Notification.objects.filter(recipient=mentioned_user).exists()
    assert len(sent_messages) == 1
    assert sent_messages[0].to == ["bob@example.test"]
    assert "Du wurdest erwähnt" in sent_messages[0].subject
    assert "Dokument: Invoice 4711" in sent_messages[0].body
    assert sent_messages[0].alternatives[0][1] == "text/html"
    assert "Dokument: Invoice 4711" in sent_messages[0].alternatives[0][0]
    assert "In Doksio öffnen" in sent_messages[0].alternatives[0][0]


@pytest.mark.django_db
def test_set_document_tags_creates_and_replaces_assignments():
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    space = CreateDocumentSpace(tenant=tenant, name="Rechnungen").execute()
    user = get_user_model().objects.create_user(username="alice")
    document, _document_file = CreateDocumentFromUpload(
        tenant=tenant,
        title="Invoice 4711",
        space=space,
        file_obj=BytesIO(b"invoice content"),
        original_filename="invoice.pdf",
        content_type="application/pdf",
        created_by=user,
    ).execute()

    SetDocumentTags(
        document=document,
        tag_names=["Dringend", "Rückfrage"],
        actor=user,
    ).execute()
    SetDocumentTags(
        document=document,
        tag_names=["Geprüft"],
        actor=user,
    ).execute()

    assert list(
        document.tag_assignments.order_by("tag__name").values_list(
            "tag__name",
            flat=True,
        )
    ) == ["Geprüft"]
    assert AuditEvent.objects.filter(event_type="document_tags.updated").count() == 2


@pytest.mark.django_db
def test_document_detail_accepts_comment_and_tags(client):
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    space = CreateDocumentSpace(tenant=tenant, name="Rechnungen").execute()
    roles = EnsureDefaultTenantRoles(tenant=tenant).execute()
    user = get_user_model().objects.create_user(
        username="alice",
        password="secret",
    )
    TenantMembership.objects.create(
        tenant=tenant,
        user=user,
        role=roles["member"],
    )
    client.force_login(user)
    document, _document_file = CreateDocumentFromUpload(
        tenant=tenant,
        title="Invoice 4711",
        space=space,
        file_obj=BytesIO(b"invoice content"),
        original_filename="invoice.pdf",
        content_type="application/pdf",
        created_by=user,
    ).execute()

    comment_response = client.post(
        reverse(
            "documents:detail",
            kwargs={"tenant_slug": tenant.slug, "document_id": document.id},
        ),
        {
            "action": "add_comment",
            "body": "Bitte prüfen.",
        },
    )
    tag_response = client.post(
        reverse(
            "documents:detail",
            kwargs={"tenant_slug": tenant.slug, "document_id": document.id},
        ),
        {
            "action": "update_tags",
            "tag_names": "Dringend, Rückfrage",
        },
    )

    assert comment_response.status_code == 302
    assert tag_response.status_code == 302
    assert DocumentComment.objects.get(document=document).body == "Bitte prüfen."
    assert set(document.tag_assignments.values_list("tag__name", flat=True)) == {
        "Dringend",
        "Rückfrage",
    }

    response = client.get(
        reverse(
            "documents:detail",
            kwargs={"tenant_slug": tenant.slug, "document_id": document.id},
        )
    )
    content = response.content.decode()
    assert "Kommentare" in content
    assert "1 vorhanden" in content


@pytest.mark.django_db
def test_document_detail_renders_comment_mention_ui(client):
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    space = CreateDocumentSpace(tenant=tenant, name="Rechnungen").execute()
    roles = EnsureDefaultTenantRoles(tenant=tenant).execute()
    roles["member"].is_public_group = True
    roles["member"].save(update_fields=["is_public_group", "updated_at"])
    user = get_user_model().objects.create_user(
        username="alice",
        password="secret",
    )
    mentioned_user = get_user_model().objects.create_user(username="bob")
    TenantMembership.objects.create(
        tenant=tenant,
        user=user,
        role=roles["member"],
    )
    TenantMembership.objects.create(
        tenant=tenant,
        user=mentioned_user,
        role=roles["member"],
    )
    client.force_login(user)
    document, _document_file = CreateDocumentFromUpload(
        tenant=tenant,
        title="Invoice 4711",
        space=space,
        file_obj=BytesIO(b"invoice content"),
        original_filename="invoice.pdf",
        content_type="application/pdf",
        created_by=user,
    ).execute()
    AddDocumentComment(
        document=document,
        body="Bitte @bob prüfen.",
        actor=user,
    ).execute()

    response = client.get(
        reverse(
            "documents:detail",
            kwargs={"tenant_slug": tenant.slug, "document_id": document.id},
        )
    )

    content = response.content.decode()
    assert response.status_code == 200
    assert "document-mentions.js" in content
    assert 'data-mention-input="document-comment"' in content
    assert "data-mention-suggestions" in content
    assert "document-comment-mention-users" in content
    assert "document-comment-mention" in content
    assert "@bob" in content
    assert f"gruppe.{roles['member'].slug}" in content


@pytest.mark.django_db
def test_create_document_metadata_field_from_box_settings(client):
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    roles = EnsureDefaultTenantRoles(tenant=tenant).execute()
    box = CreateDocumentSpace(
        tenant=tenant,
        name="Rechnungen",
        slug="rechnungen",
    ).execute()
    user = get_user_model().objects.create_user(
        username="alice",
        password="secret",
    )
    TenantMembership.objects.create(
        tenant=tenant,
        user=user,
        role=roles["admin"],
    )
    client.force_login(user)

    response = client.post(
        reverse(
            "documents:settings_metadata_field_create",
            kwargs={"tenant_slug": tenant.slug, "box_id": box.id},
        ),
        {
            "name": "Belegdatum",
            "slug": "belegdatum",
            "field_type": DocumentMetadataField.FieldType.DATE,
            "help_text": "Datum auf dem Dokument",
            "choices_text": "",
            "allow_custom_choices": "",
            "einvoice_source": DocumentMetadataField.EInvoiceSource.INVOICE_DATE,
            "regex_pattern": "",
            "regex_replacement": "",
            "auto_link_matching_values": "on",
            "sort_order": "10",
            "is_required": "on",
            "propagate_to_child_spaces": "on",
            "is_active": "on",
        },
    )

    metadata_field = DocumentMetadataField.objects.get(space=box)
    assert response.status_code == 302
    assert metadata_field.name == "Belegdatum"
    assert metadata_field.field_type == DocumentMetadataField.FieldType.DATE
    assert (
        metadata_field.einvoice_source
        == DocumentMetadataField.EInvoiceSource.INVOICE_DATE
    )
    assert metadata_field.allow_custom_choices is False
    assert metadata_field.is_required is True
    assert metadata_field.propagate_to_child_spaces is True
    assert metadata_field.auto_link_matching_values is True


@pytest.mark.django_db
def test_tenant_admin_can_test_metadata_ocr_regex(client):
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    roles = EnsureDefaultTenantRoles(tenant=tenant).execute()
    admin = get_user_model().objects.create_user(username="admin")
    TenantMembership.objects.create(tenant=tenant, user=admin, role=roles["admin"])
    client.force_login(admin)

    response = client.post(
        reverse(
            "documents:settings_metadata_regex_test",
            kwargs={"tenant_slug": tenant.slug},
        ),
        data=json.dumps(
            {
                "pattern": r"Auftrag:\s*(?P<number>[A-Z]+-\d+)",
                "replacement": r"\g<number>",
                "sample_text": "Rechnung\nAuftrag: AB-4711",
            }
        ),
        content_type="application/json",
    )

    assert response.status_code == 200
    assert response.json() == {
        "ok": True,
        "matched": True,
        "value": "AB-4711",
    }


@pytest.mark.django_db
def test_create_choice_metadata_field_allows_user_added_choices(client):
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    box = CreateDocumentSpace(
        tenant=tenant,
        name="Rechnungen",
        slug="rechnungen",
    ).execute()
    roles = EnsureDefaultTenantRoles(tenant=tenant).execute()
    user = get_user_model().objects.create_user(
        username="alice",
        password="secret",
    )
    TenantMembership.objects.create(
        tenant=tenant,
        user=user,
        role=roles["admin"],
    )
    client.force_login(user)

    response = client.post(
        reverse(
            "documents:settings_metadata_field_create",
            kwargs={"tenant_slug": tenant.slug, "box_id": box.id},
        ),
        {
            "name": "Kategorie",
            "slug": "kategorie",
            "field_type": DocumentMetadataField.FieldType.CHOICE,
            "help_text": "",
            "choices_text": "Rechnung",
            "allow_custom_choices": "on",
            "einvoice_source": "",
            "sort_order": "10",
            "is_active": "on",
        },
    )

    metadata_field = DocumentMetadataField.objects.get(space=box)
    assert response.status_code == 302
    assert metadata_field.allow_custom_choices is True


@pytest.mark.django_db
def test_delete_metadata_field_keeps_document_values_and_removes_workflow_use(client):
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    roles = EnsureDefaultTenantRoles(tenant=tenant).execute()
    box = CreateDocumentSpace(tenant=tenant, name="Rechnungen").execute()
    user = get_user_model().objects.create_user(
        username="admin",
        password="secret",
    )
    TenantMembership.objects.create(tenant=tenant, user=user, role=roles["admin"])
    metadata_field = CreateDocumentMetadataField(
        tenant=tenant,
        space=box,
        name="Kostenstelle",
        slug="kostenstelle",
        field_type=DocumentMetadataField.FieldType.TEXT,
    ).execute()
    document, _document_file = CreateDocumentFromUpload(
        tenant=tenant,
        title="Rechnung",
        space=box,
        file_obj=BytesIO(b"invoice"),
        original_filename="invoice.pdf",
        content_type="application/pdf",
        auto_start_ocr=False,
    ).execute()
    document.metadata = {"kostenstelle": "4711"}
    document.save(update_fields=["metadata", "updated_at"])
    template = CreateWorkflowTemplate(
        tenant=tenant,
        name="Prüfung",
        slug="pruefung",
    ).execute()
    step = CreateWorkflowStep(
        template=template,
        name="Daten ergänzen",
        step_type=WorkflowStep.StepType.COMPLETE_METADATA,
        required_metadata_fields=[metadata_field],
    ).execute()
    client.force_login(user)
    delete_url = reverse(
        "documents:settings_metadata_field_delete",
        kwargs={
            "tenant_slug": tenant.slug,
            "box_id": box.id,
            "field_id": metadata_field.id,
        },
    )

    confirmation_response = client.get(delete_url)
    confirmation_content = confirmation_response.content.decode()
    assert confirmation_response.status_code == 200
    assert "1 Dokument" in confirmation_content
    assert "1 Workflow-Schritt" in confirmation_content

    response = client.post(delete_url, {"confirmation": "Kostenstelle"})

    document.refresh_from_db()
    assert response.status_code == 302
    assert not DocumentMetadataField.objects.filter(id=metadata_field.id).exists()
    assert document.metadata["kostenstelle"] == "4711"
    assert step.required_metadata_fields.count() == 0
    assert AuditEvent.objects.filter(
        tenant=tenant,
        event_type="document_metadata_field.deleted",
        object_id=str(metadata_field.id),
    ).exists()


@pytest.mark.django_db
def test_delete_metadata_field_can_move_values_to_inherited_compatible_field(client):
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    roles = EnsureDefaultTenantRoles(tenant=tenant).execute()
    parent = CreateDocumentSpace(tenant=tenant, name="Verträge").execute()
    child = CreateDocumentSpace(
        tenant=tenant,
        name="Lieferverträge",
        parent=parent,
    ).execute()
    target_field = CreateDocumentMetadataField(
        tenant=tenant,
        space=parent,
        name="Vertragsnummer",
        slug="vertragsnummer",
        field_type=DocumentMetadataField.FieldType.TEXT,
        propagate_to_child_spaces=True,
    ).execute()
    source_field = CreateDocumentMetadataField(
        tenant=tenant,
        space=child,
        name="Alte Vertragsnummer",
        slug="alte_vertragsnummer",
        field_type=DocumentMetadataField.FieldType.TEXT,
    ).execute()
    movable, _movable_file = CreateDocumentFromUpload(
        tenant=tenant,
        title="Vertrag A",
        space=child,
        file_obj=BytesIO(b"contract-a"),
        original_filename="a.pdf",
        content_type="application/pdf",
        auto_start_ocr=False,
    ).execute()
    conflict, _conflict_file = CreateDocumentFromUpload(
        tenant=tenant,
        title="Vertrag B",
        space=child,
        file_obj=BytesIO(b"contract-b"),
        original_filename="b.pdf",
        content_type="application/pdf",
        auto_start_ocr=False,
    ).execute()
    movable.metadata = {source_field.slug: "ALT-1"}
    movable.save(update_fields=["metadata", "updated_at"])
    conflict.metadata = {
        source_field.slug: "ALT-2",
        target_field.slug: "NEU-2",
    }
    conflict.save(update_fields=["metadata", "updated_at"])
    user = get_user_model().objects.create_user(
        username="admin-transfer",
        password="secret",
    )
    TenantMembership.objects.create(tenant=tenant, user=user, role=roles["admin"])
    client.force_login(user)

    response = client.post(
        reverse(
            "documents:settings_metadata_field_delete",
            kwargs={
                "tenant_slug": tenant.slug,
                "box_id": child.id,
                "field_id": source_field.id,
            },
        ),
        {
            "target_field": target_field.id,
            "confirmation": source_field.name,
        },
    )

    movable.refresh_from_db()
    conflict.refresh_from_db()
    assert response.status_code == 302
    assert movable.metadata == {target_field.slug: "ALT-1"}
    assert conflict.metadata == {
        source_field.slug: "ALT-2",
        target_field.slug: "NEU-2",
    }
    event = AuditEvent.objects.get(
        tenant=tenant,
        event_type="document_metadata_field.deleted",
        object_id=str(source_field.id),
    )
    assert event.data["target_field_id"] == target_field.id
    assert event.data["migrated_document_count"] == 1
    assert event.data["conflict_document_count"] == 1


@pytest.mark.django_db
def test_create_document_from_upload_prefills_metadata_from_einvoice():
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    space = CreateDocumentSpace(tenant=tenant, name="Rechnungen").execute()
    CreateDocumentMetadataField(
        tenant=tenant,
        space=space,
        name="Rechnungsdatum",
        slug="rechnungsdatum",
        field_type=DocumentMetadataField.FieldType.DATE,
        einvoice_source=DocumentMetadataField.EInvoiceSource.INVOICE_DATE,
    ).execute()
    CreateDocumentMetadataField(
        tenant=tenant,
        space=space,
        name="Verkäufer",
        slug="verkaeufer",
        field_type=DocumentMetadataField.FieldType.TEXT,
        einvoice_source=DocumentMetadataField.EInvoiceSource.SELLER_NAME,
    ).execute()
    CreateDocumentMetadataField(
        tenant=tenant,
        space=space,
        name="Netto 7 %",
        slug="netto_7",
        field_type=DocumentMetadataField.FieldType.NUMBER,
        einvoice_source=DocumentMetadataField.EInvoiceSource.TAX_NET_7,
    ).execute()
    CreateDocumentMetadataField(
        tenant=tenant,
        space=space,
        name="Netto 19 %",
        slug="netto_19",
        field_type=DocumentMetadataField.FieldType.NUMBER,
        einvoice_source=DocumentMetadataField.EInvoiceSource.TAX_NET_19,
    ).execute()

    document, _document_file = CreateDocumentFromUpload(
        tenant=tenant,
        title="",
        space=space,
        file_obj=BytesIO(_zugferd_pdf_bytes()),
        original_filename="invoice.pdf",
        content_type="application/pdf",
        auto_start_ocr=False,
    ).execute()

    document.refresh_from_db()
    assert document.metadata == {
        "rechnungsdatum": "2026-07-07",
        "verkaeufer": "Muster GmbH",
        "netto_7": "100.00",
        "netto_19": "200.00",
    }


@pytest.mark.django_db
def test_document_detail_accepts_box_metadata(client):
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    space = CreateDocumentSpace(tenant=tenant, name="Rechnungen").execute()
    roles = EnsureDefaultTenantRoles(tenant=tenant).execute()
    user = get_user_model().objects.create_user(
        username="alice",
        password="secret",
    )
    TenantMembership.objects.create(
        tenant=tenant,
        user=user,
        role=roles["member"],
    )
    CreateDocumentMetadataField(
        tenant=tenant,
        space=space,
        name="Kategorie",
        slug="kategorie",
        field_type=DocumentMetadataField.FieldType.CHOICE,
        choices=["Rechnung", "Vertrag"],
        actor=user,
    ).execute()
    document, _document_file = CreateDocumentFromUpload(
        tenant=tenant,
        title="Invoice 4711",
        space=space,
        file_obj=BytesIO(b"invoice content"),
        original_filename="invoice.pdf",
        content_type="application/pdf",
        created_by=user,
    ).execute()
    client.force_login(user)

    response = client.post(
        reverse(
            "documents:detail",
            kwargs={"tenant_slug": tenant.slug, "document_id": document.id},
        ),
        {
            "action": "update_metadata",
            "metadata_kategorie": "Rechnung",
        },
    )

    document.refresh_from_db()
    assert response.status_code == 302
    assert document.metadata == {"kategorie": "Rechnung"}
    assert AuditEvent.objects.filter(event_type="document_metadata.updated").exists()


@pytest.mark.django_db
def test_choice_metadata_can_be_extended_from_document_detail(client):
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    space = CreateDocumentSpace(tenant=tenant, name="Rechnungen").execute()
    roles = EnsureDefaultTenantRoles(tenant=tenant).execute()
    user = get_user_model().objects.create_user(
        username="alice",
        password="secret",
    )
    TenantMembership.objects.create(
        tenant=tenant,
        user=user,
        role=roles["member"],
    )
    metadata_field = CreateDocumentMetadataField(
        tenant=tenant,
        space=space,
        name="Kategorie",
        slug="kategorie",
        field_type=DocumentMetadataField.FieldType.CHOICE,
        choices=["Rechnung"],
        allow_custom_choices=True,
    ).execute()
    document, _document_file = CreateDocumentFromUpload(
        tenant=tenant,
        title="Invoice 4711",
        space=space,
        file_obj=BytesIO(b"invoice content"),
        original_filename="invoice.pdf",
        content_type="application/pdf",
        created_by=user,
    ).execute()
    client.force_login(user)

    response = client.get(
        reverse(
            "documents:detail",
            kwargs={"tenant_slug": tenant.slug, "document_id": document.id},
        )
    )

    content = response.content.decode()
    assert response.status_code == 200
    assert "metadata-choice-control" in content
    assert "data-metadata-choice-add" in content
    assert "data-metadata-choice-combobox" in content
    assert "Auswahl suchen oder wählen" in content
    assert "<datalist" in content
    assert "data-metadata-choice-search" not in content
    assert "document-metadata.js" in content

    response = client.post(
        reverse(
            "documents:detail",
            kwargs={"tenant_slug": tenant.slug, "document_id": document.id},
        ),
        {
            "action": "update_metadata",
            "metadata_kategorie": "",
            "metadata_kategorie_new_choice": "Gutschrift",
        },
    )

    document.refresh_from_db()
    metadata_field.refresh_from_db()
    assert response.status_code == 302
    assert document.metadata == {"kategorie": "Gutschrift"}
    assert list(
        metadata_field.choice_list.items.filter(is_active=True).values_list(
            "label",
            flat=True,
        )
    ) == ["Rechnung", "Gutschrift"]
    assert AuditEvent.objects.filter(
        event_type="document_metadata_field.choice_added",
        object_id=str(metadata_field.id),
    ).exists()


@pytest.mark.django_db
def test_removed_metadata_choice_remains_available_as_existing_value(client):
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    space = CreateDocumentSpace(tenant=tenant, name="Rechnungen").execute()
    roles = EnsureDefaultTenantRoles(tenant=tenant).execute()
    user = get_user_model().objects.create_user(
        username="alice",
        password="secret",
    )
    TenantMembership.objects.create(
        tenant=tenant,
        user=user,
        role=roles["member"],
    )
    CreateDocumentMetadataField(
        tenant=tenant,
        space=space,
        name="Kategorie",
        slug="kategorie",
        field_type=DocumentMetadataField.FieldType.CHOICE,
        choices=["Aktueller Wert"],
    ).execute()
    document, _document_file = CreateDocumentFromUpload(
        tenant=tenant,
        title="Altvertrag",
        space=space,
        file_obj=BytesIO(b"content"),
        original_filename="altvertrag.pdf",
        content_type="application/pdf",
        created_by=user,
    ).execute()
    document.metadata = {"kategorie": "Entfernter Wert"}
    document.save(update_fields=["metadata"])
    client.force_login(user)
    url = reverse(
        "documents:detail",
        kwargs={"tenant_slug": tenant.slug, "document_id": document.id},
    )

    response = client.get(url)

    content = response.content.decode()
    assert response.status_code == 200
    assert "Entfernter Wert (bisheriger Wert)" in content
    assert 'data-metadata-choice-combobox="true"' in content

    response = client.post(
        url,
        {
            "action": "update_metadata",
            "metadata_kategorie": "Entfernter Wert",
        },
    )

    document.refresh_from_db()
    assert response.status_code == 302
    assert document.metadata == {"kategorie": "Entfernter Wert"}


@pytest.mark.django_db
def test_reusable_metadata_choice_list_can_serve_multiple_boxes_and_be_renamed(
    client,
):
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    first_space = CreateDocumentSpace(tenant=tenant, name="Rechnungen").execute()
    second_space = CreateDocumentSpace(tenant=tenant, name="Verträge").execute()
    roles = EnsureDefaultTenantRoles(tenant=tenant).execute()
    user = get_user_model().objects.create_user(
        username="admin",
        password="secret",
    )
    TenantMembership.objects.create(
        tenant=tenant,
        user=user,
        role=roles["admin"],
    )
    choice_list = SaveDocumentMetadataChoiceList(
        tenant=tenant,
        name="Abteilungen",
        slug="abteilungen",
        entries=["Einkauf", "Vertrieb"],
    ).execute()
    client.force_login(user)

    for space, slug in ((first_space, "abteilung"), (second_space, "bereich")):
        response = client.post(
            reverse(
                "documents:settings_metadata_field_create",
                kwargs={"tenant_slug": tenant.slug, "box_id": space.id},
            ),
            {
                "name": "Abteilung",
                "slug": slug,
                "field_type": DocumentMetadataField.FieldType.CHOICE,
                "choice_list": choice_list.id,
                "sort_order": 100,
                "is_active": "on",
            },
        )
        assert response.status_code == 302

    fields = DocumentMetadataField.objects.filter(choice_list=choice_list)
    assert fields.count() == 2

    selected_item = choice_list.items.get(label="Einkauf")
    document, _file = CreateDocumentFromUpload(
        tenant=tenant,
        title="Testdokument",
        space=first_space,
        file_obj=BytesIO(b"content"),
        original_filename="test.pdf",
        content_type="application/pdf",
        created_by=user,
    ).execute()
    document.metadata = {"abteilung": selected_item.value}
    document.save(update_fields=["metadata"])

    response = client.post(
        reverse(
            "documents:settings_metadata_choice_list_edit",
            kwargs={"tenant_slug": tenant.slug, "list_id": choice_list.id},
        ),
        {
            "action": "update_item",
            "item_id": selected_item.id,
            "label": "Beschaffung",
            "is_active": "on",
        },
    )

    assert response.status_code == 302
    selected_item.refresh_from_db()
    document.refresh_from_db()
    assert selected_item.label == "Beschaffung"
    assert document.metadata == {"abteilung": selected_item.value}

    response = client.get(
        reverse(
            "documents:detail",
            kwargs={"tenant_slug": tenant.slug, "document_id": document.id},
        )
    )
    assert "Beschaffung" in response.content.decode()

    response = client.post(
        reverse(
            "documents:settings_metadata_choice_list_edit",
            kwargs={"tenant_slug": tenant.slug, "list_id": choice_list.id},
        ),
        {
            "action": "update_item",
            "item_id": selected_item.id,
            "label": "Beschaffung",
        },
    )

    assert response.status_code == 302
    selected_item.refresh_from_db()
    assert selected_item.is_active is False

    response = client.get(
        reverse(
            "documents:detail",
            kwargs={"tenant_slug": tenant.slug, "document_id": document.id},
        )
    )
    content = response.content.decode()
    assert "Beschaffung (bisheriger Wert)" in content


@pytest.mark.django_db
def test_child_document_box_inherits_parent_metadata_fields(client):
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    parent_space = CreateDocumentSpace(
        tenant=tenant,
        name="Rechnungen",
        slug="rechnungen",
    ).execute()
    child_space = CreateDocumentSpace(
        tenant=tenant,
        parent=parent_space,
        name="Eingang",
        slug="eingang",
    ).execute()
    roles = EnsureDefaultTenantRoles(tenant=tenant).execute()
    user = get_user_model().objects.create_user(
        username="alice",
        password="secret",
    )
    TenantMembership.objects.create(
        tenant=tenant,
        user=user,
        role=roles["member"],
    )
    CreateDocumentMetadataField(
        tenant=tenant,
        space=parent_space,
        name="Kostenstelle",
        slug="kostenstelle",
        field_type=DocumentMetadataField.FieldType.TEXT,
    ).execute()
    CreateDocumentMetadataField(
        tenant=tenant,
        space=child_space,
        name="Projekt",
        slug="projekt",
        field_type=DocumentMetadataField.FieldType.TEXT,
    ).execute()
    document, _document_file = CreateDocumentFromUpload(
        tenant=tenant,
        title="Eingangsrechnung",
        space=child_space,
        file_obj=BytesIO(b"child inherited metadata"),
        original_filename="invoice.pdf",
        content_type="application/pdf",
        created_by=user,
    ).execute()
    client.force_login(user)

    response = client.get(
        reverse(
            "documents:detail",
            kwargs={"tenant_slug": tenant.slug, "document_id": document.id},
        )
    )

    content = response.content.decode()
    assert response.status_code == 200
    assert "Kostenstelle" in content
    assert "Projekt" in content

    response = client.post(
        reverse(
            "documents:detail",
            kwargs={"tenant_slug": tenant.slug, "document_id": document.id},
        ),
        {
            "action": "update_metadata",
            "metadata_kostenstelle": "4711",
            "metadata_projekt": "Umbau",
        },
    )

    document.refresh_from_db()
    assert response.status_code == 302
    assert document.metadata == {
        "kostenstelle": "4711",
        "projekt": "Umbau",
    }


@pytest.mark.django_db
def test_child_document_box_rejects_parent_metadata_slug(client):
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    parent_space = CreateDocumentSpace(
        tenant=tenant,
        name="Rechnungen",
        slug="rechnungen",
    ).execute()
    child_space = CreateDocumentSpace(
        tenant=tenant,
        parent=parent_space,
        name="Eingang",
        slug="eingang",
    ).execute()
    roles = EnsureDefaultTenantRoles(tenant=tenant).execute()
    user = get_user_model().objects.create_user(
        username="admin",
        password="secret",
    )
    TenantMembership.objects.create(
        tenant=tenant,
        user=user,
        role=roles["admin"],
    )
    CreateDocumentMetadataField(
        tenant=tenant,
        space=parent_space,
        name="Kostenstelle",
        slug="kostenstelle",
        field_type=DocumentMetadataField.FieldType.TEXT,
    ).execute()
    client.force_login(user)

    response = client.post(
        reverse(
            "documents:settings_metadata_field_create",
            kwargs={"tenant_slug": tenant.slug, "box_id": child_space.id},
        ),
        {
            "name": "Kostenstelle lokal",
            "slug": "kostenstelle",
            "field_type": DocumentMetadataField.FieldType.TEXT,
            "help_text": "",
            "choices_text": "",
            "einvoice_source": "",
            "sort_order": "10",
            "is_active": "on",
        },
    )

    content = response.content.decode()
    assert response.status_code == 200
    assert "kollidiert mit einem Feld im wirksamen Boxenbereich" in content
    assert DocumentMetadataField.objects.filter(space=child_space).count() == 0


@pytest.mark.django_db
def test_parent_metadata_field_can_be_limited_to_its_own_box(client):
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    parent_space = CreateDocumentSpace(
        tenant=tenant,
        name="Rechnungen",
        slug="rechnungen",
    ).execute()
    child_space = CreateDocumentSpace(
        tenant=tenant,
        parent=parent_space,
        name="Eingang",
        slug="eingang",
    ).execute()
    roles = EnsureDefaultTenantRoles(tenant=tenant).execute()
    user = get_user_model().objects.create_user(username="alice", password="secret")
    TenantMembership.objects.create(tenant=tenant, user=user, role=roles["admin"])
    CreateDocumentMetadataField(
        tenant=tenant,
        space=parent_space,
        name="Kostenstelle",
        slug="kostenstelle",
        field_type=DocumentMetadataField.FieldType.TEXT,
        propagate_to_child_spaces=False,
    ).execute()
    client.force_login(user)

    response = client.post(
        reverse(
            "documents:settings_metadata_field_create",
            kwargs={"tenant_slug": tenant.slug, "box_id": child_space.id},
        ),
        {
            "name": "Kostenstelle lokal",
            "slug": "kostenstelle",
            "field_type": DocumentMetadataField.FieldType.TEXT,
            "help_text": "",
            "choices_text": "",
            "einvoice_source": "",
            "sort_order": "10",
            "is_active": "on",
        },
    )

    assert response.status_code == 302
    assert DocumentMetadataField.objects.filter(
        space=child_space,
        slug="kostenstelle",
    ).exists()


@pytest.mark.django_db
def test_document_detail_uses_return_url_and_document_navigation(client):
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    space = CreateDocumentSpace(tenant=tenant, name="Rechnungen").execute()
    roles = EnsureDefaultTenantRoles(tenant=tenant).execute()
    user = get_user_model().objects.create_user(
        username="alice",
        password="secret",
    )
    TenantMembership.objects.create(
        tenant=tenant,
        user=user,
        role=roles["viewer"],
    )
    previous_document, _previous_file = CreateDocumentFromUpload(
        tenant=tenant,
        title="Rechnung 1",
        space=space,
        file_obj=BytesIO(b"previous"),
        original_filename="previous.pdf",
        content_type="application/pdf",
    ).execute()
    current_document, _current_file = CreateDocumentFromUpload(
        tenant=tenant,
        title="Rechnung 2",
        space=space,
        file_obj=BytesIO(b"current"),
        original_filename="current.pdf",
        content_type="application/pdf",
    ).execute()
    next_document, _next_file = CreateDocumentFromUpload(
        tenant=tenant,
        title="Rechnung 3",
        space=space,
        file_obj=BytesIO(b"next"),
        original_filename="next.pdf",
        content_type="application/pdf",
    ).execute()
    back_url = reverse("documents:list", kwargs={"tenant_slug": tenant.slug})
    document_nav = f"{previous_document.id},{current_document.id},{next_document.id}"
    client.force_login(user)

    response = client.get(
        reverse(
            "documents:detail",
            kwargs={"tenant_slug": tenant.slug, "document_id": current_document.id},
        ),
        {"back": back_url, "nav": document_nav},
    )

    content = response.content.decode()
    assert response.status_code == 200
    assert f'href="{back_url}"' in content
    assert "Vorheriges" in content
    assert "Nächstes" in content
    assert "Dokument 2 von 3" in content
    assert "Weitere Datei" not in content
    assert (
        reverse(
            "documents:detail",
            kwargs={"tenant_slug": tenant.slug, "document_id": previous_document.id},
        )
        in content
    )
    assert (
        reverse(
            "documents:detail",
            kwargs={"tenant_slug": tenant.slug, "document_id": next_document.id},
        )
        in content
    )


@pytest.mark.django_db
def test_document_navigation_spans_the_complete_paginated_list(client):
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    space = CreateDocumentSpace(tenant=tenant, name="Rechnungen").execute()
    roles = EnsureDefaultTenantRoles(tenant=tenant).execute()
    user = get_user_model().objects.create_user(
        username="alice",
        password="secret",
    )
    TenantMembership.objects.create(
        tenant=tenant,
        user=user,
        role=roles["viewer"],
    )
    documents = [
        Document.objects.create(
            tenant=tenant,
            space=space,
            title=f"Dokument {number:02d}",
            created_by=user,
        )
        for number in range(26)
    ]
    client.force_login(user)
    list_url = (
        reverse(
            "documents:box",
            kwargs={"tenant_slug": tenant.slug, "box_id": space.id},
        )
        + "?page=1"
    )

    list_response = client.get(list_url)
    assert list_response.status_code == 200
    navigation = DocumentNavigationContext.objects.get(
        tenant=tenant,
        user=user,
        source_key__isnull=False,
    )
    assert navigation.document_ids == []
    assert navigation.namespace == f"document-box:{space.id}"
    assert navigation.query_string == ""
    assert navigation.total_count == 26

    current_document = documents[1]
    detail_response = client.get(
        reverse(
            "documents:detail",
            kwargs={
                "tenant_slug": tenant.slug,
                "document_id": current_document.id,
            },
        ),
        {
            "back": list_url,
            "nav": str(navigation.token),
            "nav_position": "25",
        },
    )
    content = detail_response.content.decode()

    assert detail_response.status_code == 200
    assert "Dokument 25 von 26" in content
    assert (
        reverse(
            "documents:detail",
            kwargs={"tenant_slug": tenant.slug, "document_id": documents[0].id},
        )
        in content
    )
    assert "Vorheriges Dokument" in content
    assert "Nächstes Dokument" in content
    assert f'href="{list_url}" aria-label="Ganze Liste"' in content


@pytest.mark.django_db
def test_document_navigation_keeps_legacy_stored_id_contexts_working(client):
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    space = CreateDocumentSpace(tenant=tenant, name="Rechnungen").execute()
    roles = EnsureDefaultTenantRoles(tenant=tenant).execute()
    user = get_user_model().objects.create_user(
        username="alice",
        password="secret",
    )
    TenantMembership.objects.create(
        tenant=tenant,
        user=user,
        role=roles["viewer"],
    )
    documents = [
        Document.objects.create(
            tenant=tenant,
            space=space,
            title=f"Dokument {number}",
            created_by=user,
        )
        for number in range(3)
    ]
    navigation = DocumentNavigationContext.objects.create(
        tenant=tenant,
        user=user,
        source_key="legacy-navigation",
        document_ids=[document.id for document in documents],
    )
    client.force_login(user)

    response = client.get(
        reverse(
            "documents:detail",
            kwargs={
                "tenant_slug": tenant.slug,
                "document_id": documents[1].id,
            },
        ),
        {
            "back": reverse(
                "documents:list",
                kwargs={"tenant_slug": tenant.slug},
            ),
            "nav": str(navigation.token),
        },
    )
    content = response.content.decode()

    assert response.status_code == 200
    assert "Dokument 2 von 3" in content
    assert (
        reverse(
            "documents:detail",
            kwargs={"tenant_slug": tenant.slug, "document_id": documents[0].id},
        )
        in content
    )
    assert (
        reverse(
            "documents:detail",
            kwargs={"tenant_slug": tenant.slug, "document_id": documents[2].id},
        )
        in content
    )


@pytest.mark.django_db
def test_document_core_metadata_edit_prefills_fields(client):
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    space = CreateDocumentSpace(tenant=tenant, name="Rechnungen").execute()
    roles = EnsureDefaultTenantRoles(tenant=tenant).execute()
    user = get_user_model().objects.create_user(
        username="alice",
        password="secret",
    )
    TenantMembership.objects.create(
        tenant=tenant,
        user=user,
        role=roles["member"],
    )
    document, _document_file = CreateDocumentFromUpload(
        tenant=tenant,
        title="Invoice 4711",
        space=space,
        file_obj=BytesIO(b"invoice content"),
        original_filename="invoice.pdf",
        content_type="application/pdf",
        created_by=user,
        document_date=date(2026, 3, 14),
    ).execute()
    client.force_login(user)

    response = client.get(
        reverse(
            "documents:core_metadata_edit",
            kwargs={"tenant_slug": tenant.slug, "document_id": document.id},
        )
    )

    assert response.status_code == 200
    content = response.content.decode()
    assert 'name="title"' in content
    assert 'value="Invoice 4711"' in content
    assert 'name="document_date"' in content
    assert 'value="14.03.2026"' in content
    assert 'name="space"' in content


@pytest.mark.django_db
def test_document_core_metadata_edit_updates_core_metadata(client):
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    space = CreateDocumentSpace(tenant=tenant, name="Rechnungen").execute()
    roles = EnsureDefaultTenantRoles(tenant=tenant).execute()
    user = get_user_model().objects.create_user(
        username="alice",
        password="secret",
    )
    TenantMembership.objects.create(
        tenant=tenant,
        user=user,
        role=roles["member"],
    )
    document, _document_file = CreateDocumentFromUpload(
        tenant=tenant,
        title="Alter Titel",
        space=space,
        file_obj=BytesIO(b"invoice content"),
        original_filename="invoice.pdf",
        content_type="application/pdf",
        created_by=user,
        document_date=date(2026, 3, 14),
    ).execute()
    document.title_source = Document.TitleSource.OCR
    document.save(update_fields=["title_source"])
    client.force_login(user)
    back_url = (
        reverse("search:documents", kwargs={"tenant_slug": tenant.slug}) + "?q=alt"
    )
    document_nav = str(document.id)

    response = client.post(
        (
            reverse(
                "documents:core_metadata_edit",
                kwargs={"tenant_slug": tenant.slug, "document_id": document.id},
            )
            + f"?back={quote(back_url, safe='')}&nav={document_nav}&nav_position=1"
        ),
        {
            "title": "Neuer Titel",
            "document_date": "2026-04-01",
            "space": space.id,
        },
    )

    document.refresh_from_db()
    event = AuditEvent.objects.get(event_type="document_core_metadata.updated")
    assert response.status_code == 302
    assert response.headers["Location"].endswith(
        f"?back={quote(back_url, safe='')}&nav={document_nav}&nav_position=1"
    )
    assert document.title == "Neuer Titel"
    assert document.title_source == Document.TitleSource.MANUAL
    assert document.document_date == date(2026, 4, 1)
    assert event.data["previous_title"] == "Alter Titel"
    assert event.data["title"] == "Neuer Titel"
    assert event.data["space_changed"] is False


@pytest.mark.django_db
def test_document_core_metadata_edit_moves_document_and_cleans_workflows(
    client,
    django_capture_on_commit_callbacks,
):
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    old_space = CreateDocumentSpace(
        tenant=tenant,
        name="Eingangsrechnungen",
        slug="eingangsrechnungen",
    ).execute()
    new_space = CreateDocumentSpace(
        tenant=tenant,
        name="Geprüfte Rechnungen",
        slug="gepruefte-rechnungen",
    ).execute()
    roles = EnsureDefaultTenantRoles(tenant=tenant).execute()
    user = get_user_model().objects.create_user(
        username="alice",
        password="secret",
    )
    TenantMembership.objects.create(
        tenant=tenant,
        user=user,
        role=roles["member"],
    )
    old_template = CreateWorkflowTemplate(
        tenant=tenant,
        name="Alte Prüfung",
        slug="alte-pruefung",
        trigger_type=WorkflowTemplate.TriggerType.DOCUMENT_CREATED,
        document_spaces=[old_space],
    ).execute()
    CreateWorkflowStep(
        template=old_template,
        name="Alt prüfen",
        step_type="task",
    ).execute()
    new_template = CreateWorkflowTemplate(
        tenant=tenant,
        name="Neue Prüfung",
        slug="neue-pruefung",
        trigger_type=WorkflowTemplate.TriggerType.DOCUMENT_CREATED,
        document_spaces=[new_space],
    ).execute()
    CreateWorkflowStep(
        template=new_template,
        name="Neu prüfen",
        step_type="task",
    ).execute()
    with django_capture_on_commit_callbacks(execute=True):
        document, _document_file = CreateDocumentFromUpload(
            tenant=tenant,
            title="Rechnung",
            space=old_space,
            file_obj=BytesIO(b"invoice content to move"),
            original_filename="invoice.pdf",
            content_type="application/pdf",
            created_by=user,
        ).execute()
    old_instance = WorkflowInstance.objects.get(
        document=document,
        template=old_template,
    )
    old_task = WorkflowTask.objects.get(instance=old_instance)
    client.force_login(user)

    with django_capture_on_commit_callbacks(execute=True):
        response = client.post(
            reverse(
                "documents:core_metadata_edit",
                kwargs={"tenant_slug": tenant.slug, "document_id": document.id},
            ),
            {
                "title": "Rechnung verschoben",
                "document_date": "",
                "space": new_space.id,
            },
        )

    document.refresh_from_db()
    old_instance.refresh_from_db()
    old_task.refresh_from_db()
    new_instance = WorkflowInstance.objects.get(
        document=document,
        template=new_template,
    )
    new_task = WorkflowTask.objects.get(instance=new_instance)
    event = AuditEvent.objects.get(
        event_type="document_core_metadata.updated",
        object_id=str(document.id),
    )

    assert response.status_code == 302
    assert document.space == new_space
    assert old_instance.status == WorkflowInstance.Status.CANCELLED
    assert old_task.status == WorkflowTask.Status.CANCELLED
    assert new_instance.status == WorkflowInstance.Status.RUNNING
    assert new_task.status == WorkflowTask.Status.OPEN
    assert event.data["space_changed"] is True
    assert event.data["previous_space_path"] == old_space.path
    assert event.data["space_path"] == new_space.path
    assert AuditEvent.objects.filter(
        event_type="workflow_instance.cancelled",
        object_id=str(old_instance.id),
    ).exists()


@pytest.mark.django_db
def test_admin_can_soft_delete_document_and_cancel_open_workflows(client):
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    space = CreateDocumentSpace(tenant=tenant, name="Rechnungen").execute()
    roles = EnsureDefaultTenantRoles(tenant=tenant).execute()
    user = get_user_model().objects.create_user(
        username="admin",
        password="secret",
    )
    TenantMembership.objects.create(
        tenant=tenant,
        user=user,
        role=roles["admin"],
    )
    template = CreateWorkflowTemplate(
        tenant=tenant,
        name="Rechnungsprüfung",
        slug="rechnungspruefung",
    ).execute()
    CreateWorkflowStep(
        template=template,
        name="Prüfen",
        step_type="task",
    ).execute()
    document, _document_file = CreateDocumentFromUpload(
        tenant=tenant,
        title="Zu löschen",
        space=space,
        file_obj=BytesIO(b"delete me"),
        original_filename="delete-me.pdf",
        content_type="application/pdf",
        created_by=user,
    ).execute()
    instance = StartWorkflowForDocument(
        template=template,
        document=document,
        actor=user,
    ).execute()
    task = WorkflowTask.objects.get(instance=instance)
    client.force_login(user)

    response = client.get(
        reverse(
            "documents:delete",
            kwargs={"tenant_slug": tenant.slug, "document_id": document.id},
        )
    )

    content = response.content.decode()
    assert response.status_code == 200
    assert '<select name="reason"' in content
    assert '<option value="Testupload">Testupload</option>' in content
    assert "<textarea" not in content

    response = client.post(
        reverse(
            "documents:delete",
            kwargs={"tenant_slug": tenant.slug, "document_id": document.id},
        ),
        {"reason": "Testupload"},
    )

    document.refresh_from_db()
    instance.refresh_from_db()
    task.refresh_from_db()
    event = AuditEvent.objects.get(
        event_type="document.deleted",
        object_id=str(document.id),
    )
    assert response.status_code == 302
    assert document.status == Document.Status.DELETED
    assert document.deleted_reason == "Testupload"
    assert document.deleted_by == user
    assert document.deleted_at is not None
    assert instance.status == WorkflowInstance.Status.CANCELLED
    assert task.status == WorkflowTask.Status.CANCELLED
    assert event.data["reason"] == "Testupload"
    assert event.data["cancelled_workflow_instance_ids"] == [instance.id]

    response = client.get(
        reverse(
            "documents:box",
            kwargs={"tenant_slug": tenant.slug, "box_id": space.id},
        )
    )
    assert response.context["documents_count"] == 0
    assert "Zu löschen" not in response.content.decode()

    response = client.get(
        reverse(
            "documents:detail",
            kwargs={"tenant_slug": tenant.slug, "document_id": document.id},
        )
    )
    assert response.status_code == 404


@pytest.mark.django_db
def test_member_without_delete_permission_cannot_delete_document(client):
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    space = CreateDocumentSpace(tenant=tenant, name="Rechnungen").execute()
    roles = EnsureDefaultTenantRoles(tenant=tenant).execute()
    user = get_user_model().objects.create_user(
        username="alice",
        password="secret",
    )
    TenantMembership.objects.create(
        tenant=tenant,
        user=user,
        role=roles["member"],
    )
    document, _document_file = CreateDocumentFromUpload(
        tenant=tenant,
        title="Nicht löschbar",
        space=space,
        file_obj=BytesIO(b"content"),
        original_filename="document.pdf",
        content_type="application/pdf",
        created_by=user,
    ).execute()
    client.force_login(user)

    detail_response = client.get(
        reverse(
            "documents:detail",
            kwargs={"tenant_slug": tenant.slug, "document_id": document.id},
        )
    )
    delete_response = client.post(
        reverse(
            "documents:delete",
            kwargs={"tenant_slug": tenant.slug, "document_id": document.id},
        ),
        {"reason": "Soll nicht gehen"},
    )

    document.refresh_from_db()
    assert detail_response.status_code == 200
    assert "Dokument löschen" not in detail_response.content.decode()
    assert delete_response.status_code == 403
    assert document.status == Document.Status.ACTIVE
    assert not AuditEvent.objects.filter(event_type="document.deleted").exists()


@pytest.mark.django_db
def test_update_document_metadata_writes_audit_event():
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    space = CreateDocumentSpace(tenant=tenant, name="Rechnungen").execute()
    user = get_user_model().objects.create_user(username="alice")
    document, _document_file = CreateDocumentFromUpload(
        tenant=tenant,
        title="Invoice 4711",
        space=space,
        file_obj=BytesIO(b"invoice content"),
        original_filename="invoice.pdf",
        content_type="application/pdf",
        created_by=user,
    ).execute()

    UpdateDocumentMetadata(
        document=document,
        metadata={"vorgang": "Prüfung"},
        actor=user,
    ).execute()

    document.refresh_from_db()
    assert document.metadata == {"vorgang": "Prüfung"}
    assert AuditEvent.objects.filter(event_type="document_metadata.updated").exists()


@pytest.mark.django_db
def test_ocr_regex_fills_empty_text_metadata_without_overwriting_value():
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    space = CreateDocumentSpace(tenant=tenant, name="Rechnungen").execute()
    CreateDocumentMetadataField(
        tenant=tenant,
        space=space,
        name="Auftragsnummer",
        slug="auftragsnummer",
        field_type=DocumentMetadataField.FieldType.TEXT,
        regex_pattern=r"Auftrag:\s*(?P<number>[A-Z]+-\d+)",
        regex_replacement=r"\g<number>",
    ).execute()
    document, _document_file = CreateDocumentFromUpload(
        tenant=tenant,
        title="Rechnung",
        space=space,
        file_obj=BytesIO(b"invoice"),
        original_filename="rechnung.pdf",
        content_type="application/pdf",
        auto_start_ocr=False,
    ).execute()

    ApplyOcrMetadataRules(
        document=document,
        ocr_text="Rechnung\nAuftrag: AB-4711",
    ).execute()
    document.refresh_from_db()
    assert document.metadata["auftragsnummer"] == "AB-4711"

    document.metadata = {"auftragsnummer": "MANUELL-1"}
    document.save(update_fields=["metadata", "updated_at"])
    ApplyOcrMetadataRules(
        document=document,
        ocr_text="Auftrag: AB-9999",
    ).execute()
    document.refresh_from_db()
    assert document.metadata["auftragsnummer"] == "MANUELL-1"


@pytest.mark.django_db
def test_matching_metadata_values_create_and_reconcile_automatic_relations():
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    space = CreateDocumentSpace(tenant=tenant, name="Belege").execute()
    field = CreateDocumentMetadataField(
        tenant=tenant,
        space=space,
        name="Vorgangsnummer",
        slug="vorgangsnummer",
        field_type=DocumentMetadataField.FieldType.TEXT,
        auto_link_matching_values=True,
    ).execute()
    first, _first_file = CreateDocumentFromUpload(
        tenant=tenant,
        title="Erster Beleg",
        space=space,
        file_obj=BytesIO(b"first"),
        original_filename="first.pdf",
        content_type="application/pdf",
        auto_start_ocr=False,
    ).execute()
    second, _second_file = CreateDocumentFromUpload(
        tenant=tenant,
        title="Zweiter Beleg",
        space=space,
        file_obj=BytesIO(b"second"),
        original_filename="second.pdf",
        content_type="application/pdf",
        auto_start_ocr=False,
    ).execute()
    UpdateDocumentMetadata(first, {field.slug: "V-4711"}).execute()
    UpdateDocumentMetadata(second, {field.slug: "V-4711"}).execute()

    relation = DocumentRelation.objects.get()
    assert relation.automatic_metadata_field == field

    UpdateDocumentMetadata(second, {field.slug: "V-9999"}).execute()
    assert not DocumentRelation.objects.exists()

    AddDocumentRelation(document=first, related_document=second).execute()
    UpdateDocumentMetadata(second, {field.slug: "V-4711"}).execute()
    UpdateDocumentMetadata(second, {field.slug: "V-9999"}).execute()
    manual_relation = DocumentRelation.objects.get()
    assert manual_relation.automatic_metadata_field is None


@pytest.mark.django_db
def test_metadata_link_maintenance_reconciles_existing_box_documents():
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    space = CreateDocumentSpace(tenant=tenant, name="Altbestand").execute()
    CreateDocumentMetadataField(
        tenant=tenant,
        space=space,
        name="Vorgang",
        slug="vorgang",
        field_type=DocumentMetadataField.FieldType.TEXT,
        auto_link_matching_values=True,
    ).execute()
    documents = [
        Document.objects.create(
            tenant=tenant,
            space=space,
            title=f"Altbeleg {index}",
            metadata={"vorgang": "ALT-4711"},
        )
        for index in range(2)
    ]
    job = DocumentBoxMetadataLinkJob.objects.create(
        tenant=tenant,
        document_space=space,
        total_documents=2,
        max_document_id=documents[-1].id,
    )

    result = process_document_box_metadata_link_job.run(job.id)

    job.refresh_from_db()
    assert result["status"] == DocumentBoxMetadataLinkJob.Status.COMPLETED
    assert job.processed_documents == 2
    assert job.changed_relations == 1
    assert DocumentRelation.objects.get().automatic_metadata_field is not None


@pytest.mark.django_db
def test_tenant_admin_can_start_metadata_link_maintenance(client, monkeypatch):
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    space = CreateDocumentSpace(tenant=tenant, name="Altbestand").execute()
    roles = EnsureDefaultTenantRoles(tenant=tenant).execute()
    admin = get_user_model().objects.create_user(username="admin")
    TenantMembership.objects.create(tenant=tenant, user=admin, role=roles["admin"])
    Document.objects.create(tenant=tenant, space=space, title="Altbeleg")
    queued = []
    monkeypatch.setattr(
        "doksio.documents.tasks.process_document_box_metadata_link_job.delay",
        lambda job_id: queued.append(job_id),
    )
    client.force_login(admin)

    response = client.post(
        reverse(
            "documents:settings_metadata_links",
            kwargs={"tenant_slug": tenant.slug},
        ),
        {"space": space.id, "include_children": "on"},
    )

    job = DocumentBoxMetadataLinkJob.objects.get()
    assert response.status_code == 302
    assert job.total_documents == 1
    assert job.include_children is True
    assert queued == [job.id]

    page = client.get(
        reverse(
            "documents:settings_metadata_links",
            kwargs={"tenant_slug": tenant.slug},
        )
    )
    assert page.status_code == 200
    assert "Metadaten-Verknüpfungen abgleichen" in page.content.decode()


@pytest.mark.django_db
def test_document_upload_view_rejects_user_without_tenant_membership(client):
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    user = get_user_model().objects.create_user(
        username="alice",
        password="secret",
    )
    client.force_login(user)

    response = client.get(
        reverse("documents:upload", kwargs={"tenant_slug": tenant.slug})
    )

    assert response.status_code == 403


@pytest.mark.django_db
def test_system_admin_can_access_tenant_without_membership(client):
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    user = get_user_model().objects.create_superuser(
        username="admin",
        password="secret",
    )
    client.force_login(user)

    response = client.get(
        reverse("documents:dashboard", kwargs={"tenant_slug": tenant.slug})
    )

    assert response.status_code == 200


@pytest.mark.django_db
def test_dashboard_shows_latest_10_uploads(client):
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    space = CreateDocumentSpace(tenant=tenant, name="Rechnungen").execute()
    roles = EnsureDefaultTenantRoles(tenant=tenant).execute()
    user = get_user_model().objects.create_user(
        username="alice",
        password="secret",
    )
    TenantMembership.objects.create(
        tenant=tenant,
        user=user,
        role=roles["viewer"],
    )
    for index in range(12):
        CreateDocumentFromUpload(
            tenant=tenant,
            title=f"Dokument {index}",
            space=space,
            file_obj=BytesIO(f"content {index}".encode()),
            original_filename=f"document-{index}.pdf",
            content_type="application/pdf",
        ).execute()
    client.force_login(user)

    response = client.get(
        reverse("documents:dashboard", kwargs={"tenant_slug": tenant.slug})
    )

    documents = list(response.context["documents"])
    assert response.status_code == 200
    assert len(documents) == 10
    assert documents[0].title == "Dokument 11"
    assert documents[-1].title == "Dokument 2"
    content = response.content.decode()
    assert "Letzte Uploads" in content
    assert "Dateityp" in content
    assert "PDF" in content
    assert ">Dateien<" not in content
    assert response.context["documents_count"] == 12

    response = client.get(
        reverse("documents:dashboard", kwargs={"tenant_slug": tenant.slug}),
        {"uploads_page": "2"},
    )

    documents = list(response.context["documents"])
    assert len(documents) == 2
    assert documents[0].title == "Dokument 1"
    assert documents[-1].title == "Dokument 0"


@pytest.mark.django_db
def test_document_list_paginates_documents(client):
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    space = CreateDocumentSpace(tenant=tenant, name="Rechnungen").execute()
    roles = EnsureDefaultTenantRoles(tenant=tenant).execute()
    user = get_user_model().objects.create_user(
        username="alice",
        password="secret",
    )
    TenantMembership.objects.create(
        tenant=tenant,
        user=user,
        role=roles["viewer"],
    )
    for index in range(30):
        document, _document_file = CreateDocumentFromUpload(
            tenant=tenant,
            title=f"Dokument {index}",
            space=space,
            file_obj=BytesIO(f"content {index}".encode()),
            original_filename=f"document-{index}.pdf",
            content_type="application/pdf",
        ).execute()
        if index == 29:
            template = CreateWorkflowTemplate(
                tenant=tenant,
                name="Freigabe",
                slug="freigabe",
            ).execute()
            CreateWorkflowStep(
                template=template,
                name="Sachlich prüfen",
                step_type="task",
                assigned_role=roles["viewer"],
            ).execute()
            StartWorkflowForDocument(
                template=template,
                document=document,
            ).execute()
    client.force_login(user)

    response = client.get(
        reverse(
            "documents:box",
            kwargs={"tenant_slug": tenant.slug, "box_id": space.id},
        )
    )

    documents = list(response.context["documents"])
    assert response.status_code == 200
    assert len(documents) == 25
    assert response.context["documents_count"] == 30
    content = response.content.decode()
    assert "Letzte Uploads" not in content
    assert "Dateityp" in content
    assert "PDF" in content
    assert ">Dateien<" not in content
    assert "Workflow offen 0/1" in content

    response = client.get(
        reverse(
            "documents:box",
            kwargs={"tenant_slug": tenant.slug, "box_id": space.id},
        ),
        {"page": "2"},
    )

    documents = list(response.context["documents"])
    assert len(documents) == 5
    assert documents[0].title == "Dokument 4"


@pytest.mark.django_db
def test_document_explorer_shows_direct_boxes_and_documents(client):
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    root_box = CreateDocumentSpace(
        tenant=tenant,
        name="Einkauf",
        description="Dokumente des Einkaufs",
    ).execute()
    child_box = CreateDocumentSpace(
        tenant=tenant,
        name="Rechnungen",
        parent=root_box,
    ).execute()
    sibling_box = CreateDocumentSpace(
        tenant=tenant,
        name="Personal",
    ).execute()
    roles = EnsureDefaultTenantRoles(tenant=tenant).execute()
    user = get_user_model().objects.create_user(
        username="alice",
        password="secret",
    )
    TenantMembership.objects.create(
        tenant=tenant,
        user=user,
        role=roles["viewer"],
    )
    root_document = Document.objects.create(
        tenant=tenant,
        space=root_box,
        title="Direkter Beleg",
        created_by=user,
    )
    child_document = Document.objects.create(
        tenant=tenant,
        space=child_box,
        title="Untergeordneter Beleg",
        created_by=user,
    )
    client.force_login(user)

    root_response = client.get(
        reverse("documents:list", kwargs={"tenant_slug": tenant.slug})
    )
    root_content = root_response.content.decode()
    assert root_response.status_code == 200
    assert root_box in root_response.context["child_boxes"]
    assert sibling_box in root_response.context["child_boxes"]
    assert list(root_response.context["documents"]) == []
    assert "Einkauf" in root_content
    assert "Personal" in root_content

    box_response = client.get(
        reverse(
            "documents:box",
            kwargs={"tenant_slug": tenant.slug, "box_id": root_box.id},
        )
    )
    box_content = box_response.content.decode()
    assert box_response.status_code == 200
    assert box_response.context["current_box"] == root_box
    assert list(box_response.context["child_boxes"]) == [child_box]
    assert list(box_response.context["documents"]) == [root_document]
    assert "Untergeordneter Beleg" not in box_content
    assert ">..</strong>" in box_content
    assert "?space=" + str(root_box.id) in box_content
    assert (
        reverse("search:documents", kwargs={"tenant_slug": tenant.slug})
        + "?box="
        + str(root_box.id)
        in box_content
    )

    child_response = client.get(
        reverse(
            "documents:box",
            kwargs={"tenant_slug": tenant.slug, "box_id": child_box.id},
        )
    )
    assert list(child_response.context["documents"]) == [child_document]
    assert child_response.context["parent_url"] == reverse(
        "documents:box",
        kwargs={"tenant_slug": tenant.slug, "box_id": root_box.id},
    )


@pytest.mark.django_db
def test_upload_from_document_explorer_preselects_box(client):
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    space = CreateDocumentSpace(tenant=tenant, name="Rechnungen").execute()
    roles = EnsureDefaultTenantRoles(tenant=tenant).execute()
    user = get_user_model().objects.create_user(
        username="alice",
        password="secret",
    )
    TenantMembership.objects.create(
        tenant=tenant,
        user=user,
        role=roles["member"],
    )
    client.force_login(user)

    response = client.get(
        reverse("documents:upload", kwargs={"tenant_slug": tenant.slug}),
        {"space": str(space.id)},
    )

    assert response.status_code == 200
    assert response.context["form"]["space"].value() == space.id


@pytest.mark.django_db
def test_document_explorer_sorts_only_documents_in_current_box(client):
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    space = CreateDocumentSpace(tenant=tenant, name="Rechnungen").execute()
    child_box = CreateDocumentSpace(
        tenant=tenant,
        name="Unterbox",
        parent=space,
    ).execute()
    roles = EnsureDefaultTenantRoles(tenant=tenant).execute()
    user = get_user_model().objects.create_user(
        username="alice",
        password="secret",
    )
    TenantMembership.objects.create(
        tenant=tenant,
        user=user,
        role=roles["viewer"],
    )
    document_b = Document.objects.create(
        tenant=tenant,
        space=space,
        title="Beta",
        document_date=date(2026, 1, 10),
        created_by=user,
    )
    document_a = Document.objects.create(
        tenant=tenant,
        space=space,
        title="Alpha",
        document_date=date(2026, 2, 10),
        created_by=user,
    )
    document_without_date = Document.objects.create(
        tenant=tenant,
        space=space,
        title="Ohne Datum",
        document_date=None,
        created_by=user,
    )
    client.force_login(user)
    box_url = reverse(
        "documents:box",
        kwargs={"tenant_slug": tenant.slug, "box_id": space.id},
    )

    title_response = client.get(box_url, {"sort": "title_asc"})
    assert list(title_response.context["documents"]) == [
        document_a,
        document_b,
        document_without_date,
    ]
    assert list(title_response.context["child_boxes"]) == [child_box]
    assert title_response.context["document_sort"] == "title_asc"

    date_response = client.get(box_url, {"sort": "date_desc"})
    assert list(date_response.context["documents"]) == [
        document_a,
        document_b,
        document_without_date,
    ]
    assert date_response.context["document_nav"]
    navigation = DocumentNavigationContext.objects.get(
        token=date_response.context["document_nav"]
    )
    assert list(
        document_ids_for_navigation_context(
            context=navigation,
            tenant=tenant,
            user=user,
        )
    ) == [
        document_a.id,
        document_b.id,
        document_without_date.id,
    ]


@pytest.mark.django_db
def test_document_list_uses_thumbnail_in_document_row(client, monkeypatch):
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    space = CreateDocumentSpace(tenant=tenant, name="Rechnungen").execute()
    roles = EnsureDefaultTenantRoles(tenant=tenant).execute()
    user = get_user_model().objects.create_user(
        username="alice",
        password="secret",
    )
    TenantMembership.objects.create(
        tenant=tenant,
        user=user,
        role=roles["viewer"],
    )
    monkeypatch.setattr(
        "doksio.documents.thumbnails._render_thumbnail_bytes",
        lambda _document_file: b"thumbnail-bytes",
    )
    document, document_file = CreateDocumentFromUpload(
        tenant=tenant,
        title="Bildbeleg",
        space=space,
        file_obj=BytesIO(b"image content"),
        original_filename="receipt.png",
        content_type="image/png",
        auto_start_ocr=False,
    ).execute()
    DocumentFile.objects.get(
        document=document,
        file_kind=DocumentFile.Kind.THUMBNAIL,
    )
    client.force_login(user)

    response = client.get(
        reverse(
            "documents:box",
            kwargs={"tenant_slug": tenant.slug, "box_id": space.id},
        )
    )

    content = response.content.decode()
    assert response.status_code == 200
    assert "document-row-thumbnail" in content
    assert "document-row-thumbnail-button" in content
    assert "data-document-quick-preview" in content
    assert "data-preview-open" in content
    assert "data-preview-document-url" in content
    assert "documentQuickPreviewModal" in content
    assert "document-quick-preview.js" in content
    assert "document-row-open" in content
    assert "Öffnen" in content
    assert (
        reverse(
            "documents:download",
            kwargs={"tenant_slug": tenant.slug, "file_id": document_file.id},
        )
        in content
    )
    assert 'data-preview-content-type="image/png"' in content
    assert "Vorschau Bildbeleg" in content


@pytest.mark.django_db
def test_document_detail_uses_converted_pdf_for_tiff(client, monkeypatch):
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    space = CreateDocumentSpace(tenant=tenant, name="Rechnungen").execute()
    roles = EnsureDefaultTenantRoles(tenant=tenant).execute()
    user = get_user_model().objects.create_user(
        username="alice",
        password="secret",
    )
    TenantMembership.objects.create(
        tenant=tenant,
        user=user,
        role=roles["viewer"],
    )
    monkeypatch.setattr(
        "doksio.documents.thumbnails._render_thumbnail_bytes",
        lambda _document_file: b"thumbnail-bytes",
    )
    document, original_file = CreateDocumentFromUpload(
        tenant=tenant,
        title="TIFF Scan",
        space=space,
        file_obj=BytesIO(_single_page_tiff_bytes()),
        original_filename="scan.tiff",
        content_type="image/tiff",
        auto_start_ocr=False,
    ).execute()
    client.force_login(user)

    response = client.get(
        reverse(
            "documents:detail",
            kwargs={"tenant_slug": tenant.slug, "document_id": document.id},
        )
    )

    content = response.content.decode()
    assert response.status_code == 200
    assert original_file.content_type == "application/pdf"
    assert original_file.original_filename == "scan.pdf"
    assert "data-pdf-preview" in content
    assert "data-image-preview" not in content
    original_url = reverse(
        "documents:download",
        kwargs={"tenant_slug": tenant.slug, "file_id": original_file.id},
    )
    assert original_url in content


@pytest.mark.django_db
def test_tiff_import_keeps_bilevel_scans_compact(monkeypatch):
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    space = CreateDocumentSpace(tenant=tenant, name="Rechnungen").execute()
    monkeypatch.setattr(
        "doksio.documents.thumbnails._render_thumbnail_bytes",
        lambda _document_file: b"thumbnail-bytes",
    )

    _document, original_file = CreateDocumentFromUpload(
        tenant=tenant,
        title="TIFF Scan",
        space=space,
        file_obj=BytesIO(_large_bilevel_tiff_bytes()),
        original_filename="scan.tiff",
        content_type="image/tiff",
        auto_start_ocr=False,
    ).execute()

    with default_storage.open(original_file.storage_key, "rb") as stored_file:
        stored_pdf = stored_file.read()

    assert original_file.content_type == "application/pdf"
    assert original_file.byte_size < 10_000
    assert b"CCITTFaxDecode" in stored_pdf
    assert b"DCTDecode" not in stored_pdf


@pytest.mark.django_db
def test_optimize_document_box_scans_replaces_bloated_scan_pdf(
    monkeypatch,
    django_capture_on_commit_callbacks,
):
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    space = CreateDocumentSpace(tenant=tenant, name="Rechnungen").execute()
    monkeypatch.setattr(
        "doksio.documents.thumbnails._render_thumbnail_bytes",
        lambda _document_file: b"thumbnail-bytes",
    )
    _document, document_file = CreateDocumentFromUpload(
        tenant=tenant,
        title="Scan PDF",
        space=space,
        file_obj=BytesIO(_bloated_scanned_pdf_bytes()),
        original_filename="scan.pdf",
        content_type="application/pdf",
        auto_start_ocr=False,
    ).execute()
    old_storage_key = document_file.storage_key
    old_byte_size = document_file.byte_size

    with django_capture_on_commit_callbacks(execute=True):
        result = OptimizeDocumentBoxScans(
            tenant=tenant,
            document_space=space,
        ).execute()

    document_file.refresh_from_db()
    assert result.candidates == 1
    assert result.optimized == 1
    assert document_file.byte_size < old_byte_size
    assert document_file.storage_key != old_storage_key
    assert not default_storage.exists(old_storage_key)
    assert AuditEvent.objects.filter(
        event_type="document_file.scan_optimized",
        object_id=str(document_file.id),
    ).exists()
    assert AuditEvent.objects.filter(
        event_type="document_box.scan_optimization.completed",
        object_id=str(space.id),
    ).exists()


@pytest.mark.django_db
def test_optimize_document_box_scans_accepts_light_scanner_shadows(
    monkeypatch,
    django_capture_on_commit_callbacks,
):
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    space = CreateDocumentSpace(tenant=tenant, name="Lieferscheine").execute()
    monkeypatch.setattr(
        "doksio.documents.thumbnails._render_thumbnail_bytes",
        lambda _document_file: b"thumbnail-bytes",
    )
    _document, document_file = CreateDocumentFromUpload(
        tenant=tenant,
        title="Lieferschein mit Scan-Schatten",
        space=space,
        file_obj=BytesIO(_shadowed_scanned_pdf_bytes()),
        original_filename="lieferschein.pdf",
        content_type="application/pdf",
        auto_start_ocr=False,
    ).execute()
    old_byte_size = document_file.byte_size

    with django_capture_on_commit_callbacks(execute=True):
        result = OptimizeDocumentBoxScans(
            tenant=tenant,
            document_space=space,
        ).execute()

    document_file.refresh_from_db()
    assert result.optimized == 1
    assert document_file.byte_size < old_byte_size * 0.5
    with default_storage.open(document_file.storage_key, "rb") as optimized_file:
        assert b"CCITTFaxDecode" in optimized_file.read()


@pytest.mark.django_db
def test_scan_optimization_job_processes_documents_in_batches(monkeypatch):
    from doksio.documents.tasks import process_document_box_scan_optimization_job

    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    space = CreateDocumentSpace(tenant=tenant, name="Rechnungen").execute()
    for index in range(3):
        CreateDocumentFromUpload(
            tenant=tenant,
            title=f"Scan {index}",
            space=space,
            file_obj=BytesIO(f"%PDF scan {index}".encode()),
            original_filename=f"scan-{index}.pdf",
            content_type="application/pdf",
            auto_start_ocr=False,
        ).execute()
    job = CreateDocumentBoxScanOptimizationJob(
        tenant=tenant,
        document_space=space,
        batch_size=2,
    ).execute()
    CreateDocumentFromUpload(
        tenant=tenant,
        title="Nachzügler",
        space=space,
        file_obj=BytesIO(b"%PDF scan later"),
        original_filename="scan-later.pdf",
        content_type="application/pdf",
        auto_start_ocr=False,
    ).execute()
    scheduled_job_ids = []
    monkeypatch.setattr(
        "doksio.documents.services._optimize_scanned_pdf_bytes",
        lambda document_file, dpi: None,
    )
    monkeypatch.setattr(
        "doksio.documents.tasks.process_document_box_scan_optimization_job.delay",
        lambda job_id: scheduled_job_ids.append(job_id),
    )

    first_result = process_document_box_scan_optimization_job(job.id)

    job.refresh_from_db()
    assert first_result["processed_documents"] == 2
    assert job.status == DocumentBoxScanOptimizationJob.Status.RUNNING
    assert job.processed_documents == 2
    assert job.total_documents == 3
    assert job.candidates == 2
    assert job.skipped == 2
    assert job.lease_token is None
    assert job.lease_expires_at is None
    assert scheduled_job_ids == [job.id]

    scheduled_job_ids.clear()
    second_result = process_document_box_scan_optimization_job(job.id)

    job.refresh_from_db()
    assert second_result["processed_documents"] == 3
    assert job.status == DocumentBoxScanOptimizationJob.Status.COMPLETED
    assert job.processed_documents == 3
    assert job.total_documents == 3
    assert job.candidates == 3
    assert job.skipped == 3
    assert scheduled_job_ids == []
    assert AuditEvent.objects.filter(
        event_type="document_box.scan_optimization.completed",
        object_id=str(job.id),
    ).exists()


@pytest.mark.django_db
def test_scan_optimization_job_does_not_run_while_lease_is_active(monkeypatch):
    from doksio.documents.tasks import process_document_box_scan_optimization_job

    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    space = CreateDocumentSpace(tenant=tenant, name="Rechnungen").execute()
    job = CreateDocumentBoxScanOptimizationJob(
        tenant=tenant,
        document_space=space,
    ).execute()
    active_lease_token = uuid.uuid4()
    job.status = DocumentBoxScanOptimizationJob.Status.RUNNING
    job.lease_token = active_lease_token
    job.lease_expires_at = timezone.now() + timedelta(minutes=10)
    job.save(
        update_fields=[
            "status",
            "lease_token",
            "lease_expires_at",
            "updated_at",
        ]
    )
    scheduled_job_ids = []
    monkeypatch.setattr(
        "doksio.documents.tasks.process_document_box_scan_optimization_job.delay",
        lambda job_id: scheduled_job_ids.append(job_id),
    )

    result = process_document_box_scan_optimization_job(job.id)

    assert result["claimed"] is False
    assert result["processed_documents"] == 0
    assert scheduled_job_ids == []

    resumed_result = process_document_box_scan_optimization_job(
        job.id,
        lease_token_value=str(active_lease_token),
    )

    assert resumed_result["claimed"] is True
    assert resumed_result["status"] == DocumentBoxScanOptimizationJob.Status.COMPLETED


@pytest.mark.django_db
def test_stale_scan_optimization_jobs_are_automatically_requeued(monkeypatch):
    from doksio.documents.tasks import resume_stale_scan_optimization_jobs

    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    space = CreateDocumentSpace(tenant=tenant, name="Rechnungen").execute()
    job = CreateDocumentBoxScanOptimizationJob(
        tenant=tenant,
        document_space=space,
    ).execute()
    stale_at = timezone.now() - timedelta(minutes=10)
    DocumentBoxScanOptimizationJob.objects.filter(id=job.id).update(
        status=DocumentBoxScanOptimizationJob.Status.RUNNING,
        heartbeat_at=None,
        lease_token=None,
        lease_expires_at=None,
        updated_at=stale_at,
    )
    scheduled_jobs = []
    monkeypatch.setattr(
        "doksio.documents.tasks.process_document_box_scan_optimization_job.delay",
        lambda job_id, **kwargs: scheduled_jobs.append((job_id, kwargs)),
    )

    result = resume_stale_scan_optimization_jobs()

    assert result == {"resumed_job_ids": [job.id], "count": 1}
    assert len(scheduled_jobs) == 1
    assert scheduled_jobs[0][0] == job.id
    assert uuid.UUID(scheduled_jobs[0][1]["lease_token_value"])
    job.refresh_from_db()
    assert job.lease_token is not None
    assert job.lease_expires_at > timezone.now()
    assert AuditEvent.objects.filter(
        event_type="document_box.scan_optimization.resumed",
        object_id=str(job.id),
        data__reason="automatic",
    ).exists()


@pytest.mark.django_db
def test_document_list_shows_einvoice_signal_in_document_row(client):
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    space = CreateDocumentSpace(tenant=tenant, name="Rechnungen").execute()
    roles = EnsureDefaultTenantRoles(tenant=tenant).execute()
    user = get_user_model().objects.create_user(
        username="alice",
        password="secret",
    )
    TenantMembership.objects.create(
        tenant=tenant,
        user=user,
        role=roles["viewer"],
    )
    CreateDocumentFromUpload(
        tenant=tenant,
        title="",
        space=space,
        file_obj=BytesIO(_zugferd_pdf_bytes()),
        original_filename="invoice.pdf",
        content_type="application/pdf",
        auto_start_ocr=False,
    ).execute()
    client.force_login(user)

    response = client.get(
        reverse(
            "documents:box",
            kwargs={"tenant_slug": tenant.slug, "box_id": space.id},
        )
    )

    content = response.content.decode()
    assert response.status_code == 200
    assert "document-row-einvoice-indicator" in content
    assert "eRechnungs-Daten vorhanden" in content
    assert "document-row-signal-einvoice" not in content


@pytest.mark.django_db
def test_tenant_admin_can_create_document_box_from_settings(client):
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    roles = EnsureDefaultTenantRoles(tenant=tenant).execute()
    user = get_user_model().objects.create_user(
        username="alice",
        password="secret",
    )
    TenantMembership.objects.create(
        tenant=tenant,
        user=user,
        role=roles["admin"],
    )
    client.force_login(user)

    response = client.post(
        reverse(
            "documents:settings_document_box_create",
            kwargs={"tenant_slug": tenant.slug},
        ),
        {
            "name": "Rechnungen",
            "slug": "rechnungen",
            "parent": "",
            "description": "",
        },
    )

    assert response.status_code == 302
    box = DocumentSpace.objects.get(tenant=tenant)
    assert box.path == "/rechnungen"
    assert box.review_assist_enabled is False
    assert box.advanced_review_assist_enabled is False


@pytest.mark.django_db
def test_tenant_admin_can_start_scan_optimization_from_maintenance(
    client,
    monkeypatch,
):
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    roles = EnsureDefaultTenantRoles(tenant=tenant).execute()
    space = CreateDocumentSpace(
        tenant=tenant,
        name="Rechnungen",
        slug="rechnungen",
    ).execute()
    user = get_user_model().objects.create_user(
        username="alice",
        password="secret",
    )
    TenantMembership.objects.create(
        tenant=tenant,
        user=user,
        role=roles["admin"],
    )
    scheduled_job_ids = []

    def fake_delay(job_id):
        scheduled_job_ids.append(job_id)

    monkeypatch.setattr(
        "doksio.documents.tasks.process_document_box_scan_optimization_job.delay",
        fake_delay,
    )
    client.force_login(user)

    response = client.post(
        reverse(
            "documents:settings_maintenance",
            kwargs={"tenant_slug": tenant.slug},
        ),
        {
            "space": str(space.id),
            "include_children": "on",
        },
    )

    assert response.status_code == 302
    job = DocumentBoxScanOptimizationJob.objects.get()
    assert job.document_space == space
    assert job.include_children is True
    assert job.created_by == user
    assert scheduled_job_ids == [job.id]

    get_response = client.get(
        reverse(
            "documents:settings_maintenance",
            kwargs={"tenant_slug": tenant.slug},
        )
    )
    content = get_response.content.decode()
    assert get_response.status_code == 200
    assert "Wartung" in content
    assert "Scan-Speicher" in content
    assert "Scan-Speicher optimieren" in content
    assert "Letzte Optimierungen" in content
    assert "0 / 0 Dokumente geprüft" in content


@pytest.mark.django_db
def test_tenant_admin_can_resume_stale_scan_optimization_job(
    client,
    monkeypatch,
):
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    roles = EnsureDefaultTenantRoles(tenant=tenant).execute()
    space = CreateDocumentSpace(
        tenant=tenant,
        name="Rechnungen",
        slug="rechnungen",
    ).execute()
    user = get_user_model().objects.create_user(
        username="alice",
        password="secret",
    )
    TenantMembership.objects.create(
        tenant=tenant,
        user=user,
        role=roles["admin"],
    )
    job = CreateDocumentBoxScanOptimizationJob(
        tenant=tenant,
        document_space=space,
        actor=user,
    ).execute()
    DocumentBoxScanOptimizationJob.objects.filter(id=job.id).update(
        status=DocumentBoxScanOptimizationJob.Status.RUNNING,
        heartbeat_at=None,
        lease_token=None,
        lease_expires_at=None,
        updated_at=timezone.now() - timedelta(minutes=10),
    )
    scheduled_jobs = []
    monkeypatch.setattr(
        "doksio.documents.tasks.process_document_box_scan_optimization_job.delay",
        lambda job_id, **kwargs: scheduled_jobs.append((job_id, kwargs)),
    )
    client.force_login(user)

    maintenance_url = reverse(
        "documents:settings_maintenance",
        kwargs={"tenant_slug": tenant.slug},
    )
    get_response = client.get(maintenance_url)
    post_response = client.post(
        reverse(
            "documents:settings_scan_optimization_resume",
            kwargs={
                "tenant_slug": tenant.slug,
                "job_id": job.id,
            },
        )
    )

    assert get_response.status_code == 200
    assert "Unterbrochen" in get_response.content.decode()
    assert "Fortsetzen" in get_response.content.decode()
    assert post_response.status_code == 302
    assert len(scheduled_jobs) == 1
    scheduled_job_id, scheduled_kwargs = scheduled_jobs[0]
    assert scheduled_job_id == job.id
    assert uuid.UUID(scheduled_kwargs["lease_token_value"])
    job.refresh_from_db()
    assert job.status == DocumentBoxScanOptimizationJob.Status.RUNNING
    assert job.lease_token is not None
    assert job.is_resumable is False
    assert AuditEvent.objects.filter(
        event_type="document_box.scan_optimization.resume_requested",
        actor=user,
        object_id=str(job.id),
    ).exists()


@pytest.mark.django_db
def test_scan_resume_broker_error_restores_resumable_job(
    client,
    monkeypatch,
):
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    roles = EnsureDefaultTenantRoles(tenant=tenant).execute()
    space = CreateDocumentSpace(tenant=tenant, name="Rechnungen").execute()
    user = get_user_model().objects.create_user(
        username="alice",
        password="secret",
    )
    TenantMembership.objects.create(
        tenant=tenant,
        user=user,
        role=roles["admin"],
    )
    job = CreateDocumentBoxScanOptimizationJob(
        tenant=tenant,
        document_space=space,
        actor=user,
    ).execute()
    stale_at = timezone.now() - timedelta(minutes=10)
    DocumentBoxScanOptimizationJob.objects.filter(id=job.id).update(
        status=DocumentBoxScanOptimizationJob.Status.RUNNING,
        heartbeat_at=stale_at,
        lease_token=None,
        lease_expires_at=None,
        updated_at=stale_at,
    )

    def fail_to_enqueue(*args, **kwargs):
        raise RuntimeError("Redis unavailable")

    monkeypatch.setattr(
        "doksio.documents.tasks.process_document_box_scan_optimization_job.delay",
        fail_to_enqueue,
    )
    client.force_login(user)

    response = client.post(
        reverse(
            "documents:settings_scan_optimization_resume",
            kwargs={
                "tenant_slug": tenant.slug,
                "job_id": job.id,
            },
        ),
        follow=True,
    )

    job.refresh_from_db()
    assert response.status_code == 200
    assert "konnte nicht fortgesetzt werden" in response.content.decode()
    assert job.lease_token is None
    assert job.lease_expires_at is None
    assert job.heartbeat_at == stale_at
    assert job.is_resumable is True


@pytest.mark.django_db
def test_tenant_admin_can_update_document_box_from_settings(client):
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    roles = EnsureDefaultTenantRoles(tenant=tenant).execute()
    box = CreateDocumentSpace(
        tenant=tenant,
        name="Rechnungen",
        slug="rechnungen",
    ).execute()
    child = CreateDocumentSpace(
        tenant=tenant,
        parent=box,
        name="Archiv",
        slug="archiv",
    ).execute()
    user = get_user_model().objects.create_user(
        username="alice",
        password="secret",
    )
    TenantMembership.objects.create(
        tenant=tenant,
        user=user,
        role=roles["admin"],
    )
    client.force_login(user)

    response = client.post(
        reverse(
            "documents:settings_document_box_edit",
            kwargs={"tenant_slug": tenant.slug, "box_id": box.id},
        ),
        {
            "name": "Buchhaltung",
            "slug": "buchhaltung",
            "parent": "",
            "description": "Finanzdokumente",
            "advanced_review_assist_enabled": "on",
            "is_active": "on",
        },
    )

    box.refresh_from_db()
    child.refresh_from_db()
    assert response.status_code == 302
    assert box.path == "/buchhaltung"
    assert box.review_assist_enabled is False
    assert box.advanced_review_assist_enabled is True
    assert child.path == "/buchhaltung/archiv"


@pytest.mark.django_db
def test_tenant_admin_can_delete_document_box_and_move_documents(client):
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    roles = EnsureDefaultTenantRoles(tenant=tenant).execute()
    source = CreateDocumentSpace(
        tenant=tenant,
        name="Rechnungen",
        slug="rechnungen",
    ).execute()
    child = CreateDocumentSpace(
        tenant=tenant,
        parent=source,
        name="Archiv",
        slug="archiv",
    ).execute()
    target = CreateDocumentSpace(
        tenant=tenant,
        name="Zielbox",
        slug="zielbox",
    ).execute()
    similar_prefix = CreateDocumentSpace(
        tenant=tenant,
        name="Rechnungen Alt",
        slug="rechnungen-alt",
    ).execute()
    user = get_user_model().objects.create_user(
        username="alice",
        password="secret",
    )
    TenantMembership.objects.create(
        tenant=tenant,
        user=user,
        role=roles["admin"],
    )
    client.force_login(user)
    document, _document_file = CreateDocumentFromUpload(
        tenant=tenant,
        title="Invoice 4711",
        space=child,
        file_obj=BytesIO(b"invoice content"),
        original_filename="invoice.pdf",
        content_type="application/pdf",
        created_by=user,
        auto_start_ocr=False,
    ).execute()

    response = client.post(
        reverse(
            "documents:settings_document_box_delete",
            kwargs={"tenant_slug": tenant.slug, "box_id": source.id},
        ),
        {
            "strategy": "move",
            "target_space": str(target.id),
            "delete_reason": "",
        },
    )

    source.refresh_from_db()
    child.refresh_from_db()
    target.refresh_from_db()
    similar_prefix.refresh_from_db()
    document.refresh_from_db()
    assert response.status_code == 302
    assert source.deleted_at is not None
    assert child.deleted_at is not None
    assert source.is_active is False
    assert child.is_active is False
    assert document.space == target
    assert document.status == Document.Status.ACTIVE
    assert target.deleted_at is None
    assert similar_prefix.deleted_at is None
    assert AuditEvent.objects.filter(event_type="document_space.deleted").exists()

    list_response = client.get(
        reverse(
            "documents:settings_document_boxes",
            kwargs={"tenant_slug": tenant.slug},
        )
    )
    content = list_response.content.decode()
    assert "/rechnungen</td>" not in content
    assert "/zielbox" in content


@pytest.mark.django_db
def test_tenant_admin_can_delete_document_box_and_delete_documents(client):
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    roles = EnsureDefaultTenantRoles(tenant=tenant).execute()
    source = CreateDocumentSpace(
        tenant=tenant,
        name="Rechnungen",
        slug="rechnungen",
    ).execute()
    user = get_user_model().objects.create_user(
        username="alice",
        password="secret",
    )
    TenantMembership.objects.create(
        tenant=tenant,
        user=user,
        role=roles["admin"],
    )
    client.force_login(user)
    document, _document_file = CreateDocumentFromUpload(
        tenant=tenant,
        title="Invoice 4711",
        space=source,
        file_obj=BytesIO(b"invoice content"),
        original_filename="invoice.pdf",
        content_type="application/pdf",
        created_by=user,
        auto_start_ocr=False,
    ).execute()

    response = client.post(
        reverse(
            "documents:settings_document_box_delete",
            kwargs={"tenant_slug": tenant.slug, "box_id": source.id},
        ),
        {
            "strategy": "delete_documents",
            "target_space": "",
            "delete_reason": "Falsche Dokumentenbox",
        },
    )

    source.refresh_from_db()
    document.refresh_from_db()
    assert response.status_code == 302
    assert source.deleted_at is not None
    assert source.is_active is False
    assert document.status == Document.Status.DELETED
    assert document.deleted_reason == "Falsche Dokumentenbox"
    assert AuditEvent.objects.filter(event_type="document.deleted").exists()
    assert AuditEvent.objects.filter(event_type="document_space.deleted").exists()


@pytest.mark.django_db
def test_tenant_admin_can_hard_empty_document_box(
    client,
    django_capture_on_commit_callbacks,
):
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    roles = EnsureDefaultTenantRoles(tenant=tenant).execute()
    source = CreateDocumentSpace(
        tenant=tenant,
        name="Testbox",
        slug="testbox",
    ).execute()
    child = CreateDocumentSpace(
        tenant=tenant,
        parent=source,
        name="Kindbox",
        slug="kindbox",
    ).execute()
    user = get_user_model().objects.create_user(
        username="alice",
        password="secret",
    )
    TenantMembership.objects.create(
        tenant=tenant,
        user=user,
        role=roles["admin"],
    )
    client.force_login(user)
    document, document_file = CreateDocumentFromUpload(
        tenant=tenant,
        title="Testdokument",
        space=source,
        file_obj=BytesIO(b"test content"),
        original_filename="test.pdf",
        content_type="application/pdf",
        created_by=user,
        auto_start_ocr=False,
    ).execute()
    child_document, _child_file = CreateDocumentFromUpload(
        tenant=tenant,
        title="Kinddokument",
        space=child,
        file_obj=BytesIO(b"child content"),
        original_filename="child.pdf",
        content_type="application/pdf",
        created_by=user,
        auto_start_ocr=False,
    ).execute()
    storage_key = document_file.storage_key
    OcrJob.objects.create(
        tenant=tenant,
        document_file=document_file,
        status=OcrJob.Status.SUCCEEDED,
        extracted_text="Test OCR",
    )
    DocumentSearchIndex.objects.create(
        tenant=tenant,
        document=document,
        title=document.title,
        combined_text="Test OCR",
    )
    export_run = ExportRun.objects.create(
        tenant=tenant,
        created_by=user,
    )
    ExportRunItem.objects.create(
        tenant=tenant,
        export_run=export_run,
        document=document,
        document_file=document_file,
        status=ExportRunItem.Status.EXPORTED,
    )
    assert default_storage.exists(storage_key)

    with django_capture_on_commit_callbacks(execute=True):
        response = client.post(
            reverse(
                "documents:settings_document_box_empty",
                kwargs={"tenant_slug": tenant.slug, "box_id": source.id},
            ),
            {"confirm_name": "Testbox"},
        )

    source.refresh_from_db()
    child.refresh_from_db()
    child_document.refresh_from_db()
    assert response.status_code == 302
    assert source.deleted_at is None
    assert source.is_active is True
    assert child.deleted_at is None
    assert child_document.space == child
    assert not Document.objects.filter(id=document.id).exists()
    assert not DocumentFile.objects.filter(id=document_file.id).exists()
    assert not OcrJob.objects.filter(document_file_id=document_file.id).exists()
    assert not DocumentSearchIndex.objects.filter(document_id=document.id).exists()
    assert not ExportRunItem.objects.filter(document_id=document.id).exists()
    assert not default_storage.exists(storage_key)
    assert AuditEvent.objects.filter(
        event_type="document_space.emptied",
        object_id=str(source.id),
    ).exists()


@pytest.mark.django_db
def test_document_box_hard_empty_requires_exact_box_name(client):
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    roles = EnsureDefaultTenantRoles(tenant=tenant).execute()
    source = CreateDocumentSpace(
        tenant=tenant,
        name="Testbox",
        slug="testbox",
    ).execute()
    user = get_user_model().objects.create_user(
        username="alice",
        password="secret",
    )
    TenantMembership.objects.create(
        tenant=tenant,
        user=user,
        role=roles["admin"],
    )
    client.force_login(user)
    document, document_file = CreateDocumentFromUpload(
        tenant=tenant,
        title="Testdokument",
        space=source,
        file_obj=BytesIO(b"test content"),
        original_filename="test.pdf",
        content_type="application/pdf",
        created_by=user,
        auto_start_ocr=False,
    ).execute()
    storage_key = document_file.storage_key

    response = client.post(
        reverse(
            "documents:settings_document_box_empty",
            kwargs={"tenant_slug": tenant.slug, "box_id": source.id},
        ),
        {"confirm_name": "Falsch"},
    )

    assert response.status_code == 200
    assert Document.objects.filter(id=document.id).exists()
    assert DocumentFile.objects.filter(id=document_file.id).exists()
    assert default_storage.exists(storage_key)
    assert not AuditEvent.objects.filter(event_type="document_space.emptied").exists()


@pytest.mark.django_db
def test_tenant_member_cannot_access_document_box_settings(client):
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    roles = EnsureDefaultTenantRoles(tenant=tenant).execute()
    user = get_user_model().objects.create_user(
        username="alice",
        password="secret",
    )
    TenantMembership.objects.create(
        tenant=tenant,
        user=user,
        role=roles["member"],
    )
    client.force_login(user)

    response = client.get(
        reverse(
            "documents:settings_document_boxes",
            kwargs={"tenant_slug": tenant.slug},
        )
    )

    assert response.status_code == 403
