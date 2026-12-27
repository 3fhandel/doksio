from __future__ import annotations

import hashlib
import io
import mimetypes
import re
import uuid
from contextlib import suppress
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from fnmatch import fnmatch
from pathlib import Path
from tempfile import SpooledTemporaryFile
from typing import BinaryIO

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.db import transaction
from django.db.models import Max, Q
from django.urls import reverse
from django.utils import timezone
from django.utils.text import slugify

from doksio.audit.services import RecordAuditEvent
from doksio.documents.mentions import (
    display_name_for_user,
    mentioned_entities_from_text,
)
from doksio.documents.metadata import effective_metadata_fields
from doksio.documents.models import (
    Document,
    DocumentBoxScanOptimizationJob,
    DocumentBoxTitleRefreshJob,
    DocumentComment,
    DocumentFile,
    DocumentImportBatch,
    DocumentImportBatchItem,
    DocumentInbox,
    DocumentMetadataChoiceItem,
    DocumentMetadataChoiceList,
    DocumentMetadataField,
    DocumentRelation,
    DocumentReminder,
    DocumentReviewMarker,
    DocumentSpace,
    DocumentTag,
    DocumentTagAssignment,
    DocumentTitleRule,
)
from doksio.documents.thumbnails import (
    create_preview_for_document_file,
    create_thumbnail_for_document_file,
)
from doksio.documents.title_rules import (
    DEFAULT_EINVOICE_TITLE_FORMAT,
    DEFAULT_INVOICE_OCR_TITLE_FORMAT,
    resolve_document_title_policy,
    title_from_einvoice_data,
)
from doksio.storage.services import StoreImmutableFile
from doksio.tenancy.models import Tenant


class DuplicateDocumentError(ValueError):
    def __init__(self, existing_file: DocumentFile) -> None:
        self.existing_file = existing_file
        self.existing_document = existing_file.document
        super().__init__(
            f"Diese Datei existiert bereits als Dokument {self.existing_document.id}."
        )


MERGE_IMAGE_CONTENT_TYPES = {
    "image/avif",
    "image/bmp",
    "image/gif",
    "image/jpeg",
    "image/png",
    "image/webp",
}


def merge_source_page_count(document_file: DocumentFile) -> int:
    if document_file.content_type == "application/pdf":
        return pdf_page_count(document_file)
    if document_file.content_type in MERGE_IMAGE_CONTENT_TYPES:
        return 1
    raise ValueError("Dieser Dateityp kann nicht zusammengeführt werden.")


def _suggest_upload_space(
    *,
    tenant: Tenant,
    original_filename: str,
) -> tuple[DocumentSpace | None, str, object | None]:
    from doksio.ingestion.models import ImportSource

    sources = ImportSource.objects.filter(
        tenant=tenant,
        source_type=ImportSource.SourceType.UPLOAD,
        is_active=True,
    )
    strategy_order = {
        ImportSource.TargetStrategy.RULES: 0,
        ImportSource.TargetStrategy.INTELLIGENT: 1,
        ImportSource.TargetStrategy.FIXED: 2,
    }
    filename = original_filename.rsplit("/", 1)[-1]
    for source in sorted(
        sources,
        key=lambda source: (
            strategy_order.get(source.target_strategy, 99),
            source.name.lower(),
            source.id,
        ),
    ):
        if source.target_strategy == ImportSource.TargetStrategy.RULES:
            for rule in (source.settings or {}).get("routing_rules", []):
                pattern = rule.get("pattern", "")
                document_space_id = rule.get("document_space_id")
                if (
                    not pattern
                    or not document_space_id
                    or not fnmatch(filename, pattern)
                ):
                    continue
                return (
                    DocumentSpace.objects.filter(
                        id=document_space_id,
                        tenant=tenant,
                        is_active=True,
                    ).first(),
                    f"Regel {pattern}",
                    source,
                )
        if source.document_space_id:
            return source.document_space, source.get_target_strategy_display(), source
    return None, "", None


def _iter_file_chunks(file_obj: BinaryIO, chunk_size: int = 1024 * 1024):
    if hasattr(file_obj, "chunks"):
        yield from file_obj.chunks()
        return

    while chunk := file_obj.read(chunk_size):
        yield chunk


def _buffer_and_hash_file(
    file_obj: BinaryIO,
    buffered_file: SpooledTemporaryFile,
) -> tuple[str, int]:
    digest = hashlib.sha256()
    byte_size = 0
    for chunk in _iter_file_chunks(file_obj):
        digest.update(chunk)
        byte_size += len(chunk)
        buffered_file.write(chunk)
    buffered_file.seek(0)
    return digest.hexdigest(), byte_size


def _fallback_title_from_filename(original_filename: str) -> str:
    title = original_filename.rsplit("/", 1)[-1].rsplit(".", 1)[0].strip()
    return title or original_filename or "Unbenanntes Dokument"


def _normalized_content_type(content_type: str) -> str:
    return content_type.split(";", 1)[0].strip().lower()


def _converted_pdf_filename(original_filename: str) -> str:
    path = Path(original_filename.rsplit("/", 1)[-1])
    stem = path.stem.strip()
    return f"{stem or 'document'}.pdf"


def _convert_tiff_to_pdf(
    *,
    file_obj: BinaryIO,
    original_filename: str,
) -> tuple[SpooledTemporaryFile, str, str]:
    try:
        from PIL import Image, ImageOps, ImageSequence
    except ImportError as exc:
        raise ValueError("TIFF-Konvertierung ist nicht verfügbar.") from exc

    output = SpooledTemporaryFile(max_size=10 * 1024 * 1024)  # noqa: SIM115
    try:
        with Image.open(file_obj) as image:
            pages = []
            for frame in ImageSequence.Iterator(image):
                page = ImageOps.exif_transpose(frame)
                page.load()
                if page.mode == "1":
                    page = page.copy()
                elif page.mode == "L" and _is_bilevel_image(page):
                    page = page.point(lambda value: 255 if value > 127 else 0, "1")
                elif page.mode == "RGBA":
                    background = Image.new("RGB", page.size, "white")
                    background.paste(page, mask=page.getchannel("A"))
                    page = background
                elif page.mode != "RGB":
                    page = page.convert("RGB")
                pages.append(page.copy())

            if not pages:
                raise ValueError("TIFF enthält keine Seiten.")

            first_page, *remaining_pages = pages
            first_page.save(
                output,
                format="PDF",
                save_all=True,
                append_images=remaining_pages,
                resolution=300,
            )
    except Exception as exc:
        output.close()
        raise ValueError("TIFF konnte nicht in PDF konvertiert werden.") from exc

    output.seek(0)
    return output, _converted_pdf_filename(original_filename), "application/pdf"


def _is_bilevel_image(image) -> bool:
    if image.mode == "1":
        return True
    if image.mode != "L":
        return False
    histogram = image.histogram()
    total = sum(histogram) or 1
    black_or_white = sum(histogram[:16]) + sum(histogram[240:])
    return black_or_white / total >= 0.995


def _prepare_upload_file_for_storage(
    *,
    file_obj: BinaryIO,
    original_filename: str,
    content_type: str,
) -> tuple[BinaryIO, str, str]:
    if _normalized_content_type(content_type) == "image/tiff":
        return _convert_tiff_to_pdf(
            file_obj=file_obj,
            original_filename=original_filename,
        )
    return file_obj, original_filename, content_type


def _content_type_for_upload(file_obj: BinaryIO, original_filename: str) -> str:
    content_type = getattr(file_obj, "content_type", "") or ""
    if content_type and content_type != "application/octet-stream":
        return content_type
    guessed_content_type, _encoding = mimetypes.guess_type(original_filename)
    return guessed_content_type or content_type or "application/octet-stream"


def _staged_upload_storage_key(tenant: Tenant, batch_id: int, filename: str) -> str:
    suffix = Path(filename.rsplit("/", 1)[-1]).suffix.lower()
    return f"tenants/{tenant.id}/import-batches/{batch_id}/{uuid.uuid4().hex}{suffix}"


def _save_staged_upload(
    *,
    tenant: Tenant,
    batch: DocumentImportBatch,
    uploaded_file: BinaryIO,
) -> tuple[str, int]:
    storage_key = _staged_upload_storage_key(
        tenant,
        batch.id,
        getattr(uploaded_file, "name", "") or "document",
    )
    with default_storage.open(storage_key, "wb") as stored_file:
        byte_size = 0
        for chunk in _iter_file_chunks(uploaded_file):
            byte_size += len(chunk)
            stored_file.write(chunk)
    return storage_key, byte_size


def _build_space_path(parent: DocumentSpace | None, slug: str) -> str:
    if parent is None:
        return f"/{slug}"
    return f"{parent.path.rstrip('/')}/{slug}"


def _decimal_string(value: str) -> str:
    try:
        return format(Decimal(str(value)), "f")
    except (InvalidOperation, ValueError):
        return str(value)


def _tax_breakdown_value(
    einvoice_data: dict,
    *,
    rate: str,
    amount_key: str,
) -> str:
    normalized_rate = Decimal(rate)
    for row in einvoice_data.get("tax_breakdown", []):
        try:
            row_rate = Decimal(str(row.get("rate", "")))
        except (InvalidOperation, ValueError):
            continue
        if row_rate == normalized_rate:
            return _decimal_string(row.get(amount_key, ""))
    return ""


def _tax_breakdown_summary(einvoice_data: dict) -> str:
    rows = []
    for row in einvoice_data.get("tax_breakdown", []):
        rate = row.get("rate") or "ohne Satz"
        net_amount = row.get("net_amount") or "-"
        tax_amount = row.get("tax_amount") or "-"
        rows.append(f"{rate} %: netto {net_amount}, Steuer {tax_amount}")
    return "\n".join(rows)


def _einvoice_value_for_source(einvoice_data: dict, source: str) -> str:
    if not source:
        return ""

    source_map = {
        DocumentMetadataField.EInvoiceSource.INVOICE_NUMBER: "invoice_number",
        DocumentMetadataField.EInvoiceSource.INVOICE_DATE: "invoice_date",
        DocumentMetadataField.EInvoiceSource.SELLER_NAME: "seller_name",
        DocumentMetadataField.EInvoiceSource.BUYER_NAME: "buyer_name",
        DocumentMetadataField.EInvoiceSource.CURRENCY: "currency",
        DocumentMetadataField.EInvoiceSource.LINE_TOTAL_AMOUNT: "line_total_amount",
        DocumentMetadataField.EInvoiceSource.TAX_BASIS_TOTAL_AMOUNT: (
            "tax_basis_total_amount"
        ),
        DocumentMetadataField.EInvoiceSource.TAX_TOTAL_AMOUNT: "tax_total_amount",
        DocumentMetadataField.EInvoiceSource.GRAND_TOTAL_AMOUNT: "grand_total_amount",
        DocumentMetadataField.EInvoiceSource.DUE_PAYABLE_AMOUNT: "due_payable_amount",
    }
    if source in source_map:
        return str(einvoice_data.get(source_map[source], ""))
    if source == DocumentMetadataField.EInvoiceSource.TAX_BREAKDOWN_SUMMARY:
        return _tax_breakdown_summary(einvoice_data)
    if source == DocumentMetadataField.EInvoiceSource.TAX_NET_0:
        return _tax_breakdown_value(
            einvoice_data,
            rate="0",
            amount_key="net_amount",
        )
    if source == DocumentMetadataField.EInvoiceSource.TAX_NET_7:
        return _tax_breakdown_value(
            einvoice_data,
            rate="7",
            amount_key="net_amount",
        )
    if source == DocumentMetadataField.EInvoiceSource.TAX_NET_19:
        return _tax_breakdown_value(
            einvoice_data,
            rate="19",
            amount_key="net_amount",
        )
    if source == DocumentMetadataField.EInvoiceSource.TAX_AMOUNT_7:
        return _tax_breakdown_value(
            einvoice_data,
            rate="7",
            amount_key="tax_amount",
        )
    if source == DocumentMetadataField.EInvoiceSource.TAX_AMOUNT_19:
        return _tax_breakdown_value(
            einvoice_data,
            rate="19",
            amount_key="tax_amount",
        )
    return ""


def _coerce_einvoice_metadata_value(
    value: str,
    field: DocumentMetadataField,
) -> str | bool:
    if field.field_type == DocumentMetadataField.FieldType.BOOLEAN:
        return value.lower() in {"1", "true", "ja", "yes"}
    if field.field_type == DocumentMetadataField.FieldType.NUMBER:
        return _decimal_string(value)
    if (
        field.field_type == DocumentMetadataField.FieldType.CHOICE
        and field.choice_list_id
    ):
        item = field.choice_list.items.filter(
            label__iexact=value,
            is_active=True,
        ).first()
        if item is not None:
            return item.value
    if (
        field.field_type == DocumentMetadataField.FieldType.DATE
        and len(value) == 8
        and value.isdigit()
    ):
        return f"{value[:4]}-{value[4:6]}-{value[6:]}"
    return value


def _metadata_from_einvoice(
    *,
    space: DocumentSpace,
    einvoice_data: dict,
) -> dict:
    metadata = {}
    for field in effective_metadata_fields(space):
        if not field.einvoice_source:
            continue
        value = _einvoice_value_for_source(einvoice_data, field.einvoice_source)
        if value in ("", None):
            continue
        metadata[field.slug] = _coerce_einvoice_metadata_value(str(value), field)
    return metadata


def _schedule_search_index_rebuild(document: Document) -> None:
    document_id = document.id

    def rebuild() -> None:
        from doksio.search.services import RebuildDocumentSearchIndex

        refreshed_document = Document.objects.get(id=document_id)
        RebuildDocumentSearchIndex(document=refreshed_document).execute()
        from doksio.alarms.services import EvaluateDocumentAlarms

        EvaluateDocumentAlarms(document=refreshed_document).execute()

    transaction.on_commit(rebuild)


@dataclass(frozen=True)
class SaveDocumentReminder:
    document: Document
    recipient: get_user_model()
    remind_on: date
    note: str

    @transaction.atomic
    def execute(self) -> DocumentReminder:
        reminder = (
            DocumentReminder.objects.select_for_update()
            .filter(
                document=self.document,
                recipient=self.recipient,
                completed_at__isnull=True,
            )
            .first()
        )
        if reminder is None:
            return DocumentReminder.objects.create(
                tenant=self.document.tenant,
                document=self.document,
                recipient=self.recipient,
                remind_on=self.remind_on,
                note=self.note.strip(),
            )
        reminder.remind_on = self.remind_on
        reminder.note = self.note.strip()
        reminder.notified_at = None
        reminder.save(update_fields=["remind_on", "note", "notified_at", "updated_at"])
        return reminder


@dataclass(frozen=True)
class CompleteDocumentReminder:
    reminder: DocumentReminder
    recipient: get_user_model()

    def execute(self) -> DocumentReminder:
        if self.reminder.recipient_id != self.recipient.id:
            raise ValueError("Diese Wiedervorlage gehört einem anderen Benutzer.")
        self.reminder.completed_at = timezone.now()
        self.reminder.save(update_fields=["completed_at", "updated_at"])
        return self.reminder


@dataclass(frozen=True)
class DeleteDocumentReminder:
    reminder: DocumentReminder
    recipient: get_user_model()

    def execute(self) -> None:
        if self.reminder.recipient_id != self.recipient.id:
            raise ValueError("Diese Wiedervorlage gehört einem anderen Benutzer.")
        self.reminder.delete()


@dataclass(frozen=True)
class CreateDocumentSpace:
    tenant: Tenant
    name: str
    parent: DocumentSpace | None = None
    slug: str | None = None
    description: str = ""
    datev_document_image_export_enabled: bool = False
    space_kind: str = DocumentSpace.SpaceKind.GENERAL
    review_assist_enabled: bool = False
    advanced_review_assist_enabled: bool = False
    is_active: bool = True

    @transaction.atomic
    def execute(self) -> DocumentSpace:
        if self.parent and self.parent.tenant_id != self.tenant.id:
            raise ValueError("Parent document space belongs to a different tenant.")

        slug = self.slug or slugify(self.name)
        if not slug:
            raise ValueError("Document space slug cannot be empty.")

        path = _build_space_path(self.parent, slug)
        document_space, _created = DocumentSpace.objects.get_or_create(
            tenant=self.tenant,
            path=path,
            defaults={
                "parent": self.parent,
                "name": self.name,
                "slug": slug,
                "description": self.description,
                "datev_document_image_export_enabled": (
                    self.datev_document_image_export_enabled
                ),
                "space_kind": self.space_kind,
                "review_assist_enabled": self.review_assist_enabled,
                "advanced_review_assist_enabled": (self.advanced_review_assist_enabled),
                "is_active": self.is_active,
            },
        )
        return document_space


@dataclass(frozen=True)
class UpdateDocumentSpace:
    document_space: DocumentSpace
    name: str
    parent: DocumentSpace | None = None
    slug: str | None = None
    description: str = ""
    datev_document_image_export_enabled: bool = False
    space_kind: str = DocumentSpace.SpaceKind.GENERAL
    review_assist_enabled: bool = False
    advanced_review_assist_enabled: bool = False
    is_active: bool = True

    @transaction.atomic
    def execute(self) -> DocumentSpace:
        if self.parent and self.parent.tenant_id != self.document_space.tenant_id:
            raise ValueError("Parent document space belongs to a different tenant.")
        if self.parent and self.parent.path.startswith(
            f"{self.document_space.path.rstrip('/')}/"
        ):
            raise ValueError("Document space cannot be moved below itself.")

        old_path = self.document_space.path
        slug = self.slug or slugify(self.name)
        if not slug:
            raise ValueError("Document space slug cannot be empty.")

        new_path = _build_space_path(self.parent, slug)
        self.document_space.parent = self.parent
        self.document_space.name = self.name
        self.document_space.slug = slug
        self.document_space.path = new_path
        self.document_space.description = self.description
        self.document_space.datev_document_image_export_enabled = (
            self.datev_document_image_export_enabled
        )
        self.document_space.space_kind = self.space_kind
        self.document_space.review_assist_enabled = self.review_assist_enabled
        self.document_space.advanced_review_assist_enabled = (
            self.advanced_review_assist_enabled
        )
        self.document_space.is_active = self.is_active
        self.document_space.save(
            update_fields=[
                "parent",
                "name",
                "slug",
                "path",
                "description",
                "datev_document_image_export_enabled",
                "space_kind",
                "review_assist_enabled",
                "advanced_review_assist_enabled",
                "is_active",
                "updated_at",
            ]
        )

        if old_path != new_path:
            descendants = DocumentSpace.objects.filter(
                tenant=self.document_space.tenant,
                path__startswith=f"{old_path.rstrip('/')}/",
            ).order_by("path")
            for descendant in descendants:
                descendant.path = descendant.path.replace(old_path, new_path, 1)
                descendant.save(update_fields=["path", "updated_at"])

        return self.document_space


def _create_legacy_choice_list(
    *,
    tenant: Tenant,
    name: str,
    slug: str,
    choices: list[str],
) -> DocumentMetadataChoiceList:
    base_slug = slugify(slug)[:70] or "auswahlliste"
    candidate = base_slug
    suffix = 2
    while DocumentMetadataChoiceList.objects.filter(
        tenant=tenant,
        slug=candidate,
    ).exists():
        candidate = f"{base_slug[:74]}-{suffix}"
        suffix += 1
    choice_list = DocumentMetadataChoiceList.objects.create(
        tenant=tenant,
        name=name,
        slug=candidate,
    )
    DocumentMetadataChoiceItem.objects.bulk_create(
        [
            DocumentMetadataChoiceItem(
                choice_list=choice_list,
                value=choice,
                label=choice,
                sort_order=index * 10,
            )
            for index, choice in enumerate(choices)
        ]
    )
    return choice_list


@dataclass(frozen=True)
class SaveDocumentMetadataChoiceList:
    tenant: Tenant
    name: str
    slug: str
    entries: list[str]
    is_active: bool = True
    choice_list: DocumentMetadataChoiceList | None = None

    @transaction.atomic
    def execute(self) -> DocumentMetadataChoiceList:
        choice_list = self.choice_list
        if choice_list is None:
            choice_list = DocumentMetadataChoiceList.objects.create(
                tenant=self.tenant,
                name=self.name,
                slug=self.slug,
                is_active=self.is_active,
            )
        else:
            if choice_list.tenant_id != self.tenant.id:
                raise ValueError("Choice list belongs to a different tenant.")
            choice_list.name = self.name
            choice_list.slug = self.slug
            choice_list.is_active = self.is_active
            choice_list.save(update_fields=["name", "slug", "is_active", "updated_at"])

        existing_items = list(choice_list.items.order_by("sort_order", "id"))
        by_label = {item.label.casefold(): item for item in existing_items}
        retained_ids = set()
        for index, label in enumerate(self.entries):
            item = by_label.get(label.casefold())
            if item is None:
                item = DocumentMetadataChoiceItem.objects.create(
                    choice_list=choice_list,
                    value=str(uuid.uuid4()),
                    label=label,
                    sort_order=index * 10,
                )
            else:
                item.label = label
                item.sort_order = index * 10
                item.is_active = True
                item.save(
                    update_fields=["label", "sort_order", "is_active", "updated_at"]
                )
            retained_ids.add(item.id)
        choice_list.items.exclude(id__in=retained_ids).update(is_active=False)
        return choice_list


@dataclass(frozen=True)
class CreateDocumentMetadataField:
    tenant: Tenant
    space: DocumentSpace
    name: str
    slug: str
    field_type: str
    help_text: str = ""
    choices: list[str] | None = None
    choice_list: DocumentMetadataChoiceList | None = None
    allow_custom_choices: bool = False
    einvoice_source: str = DocumentMetadataField.EInvoiceSource.NONE
    regex_pattern: str = ""
    regex_replacement: str = ""
    auto_link_matching_values: bool = False
    sort_order: int = 100
    is_required: bool = False
    propagate_to_child_spaces: bool = True
    is_active: bool = True
    actor: get_user_model() | None = None

    @transaction.atomic
    def execute(self) -> DocumentMetadataField:
        if self.space.tenant_id != self.tenant.id:
            raise ValueError("Metadata field space belongs to a different tenant.")

        choice_list = self.choice_list
        if (
            self.field_type == DocumentMetadataField.FieldType.CHOICE
            and choice_list is None
            and self.choices
        ):
            choice_list = _create_legacy_choice_list(
                tenant=self.tenant,
                name=self.name,
                slug=f"{self.space.slug}-{self.slug}",
                choices=self.choices,
            )
        if choice_list and choice_list.tenant_id != self.tenant.id:
            raise ValueError("Choice list belongs to a different tenant.")

        metadata_field = DocumentMetadataField.objects.create(
            tenant=self.tenant,
            space=self.space,
            name=self.name,
            slug=self.slug,
            field_type=self.field_type,
            help_text=self.help_text,
            choices=self.choices or [],
            choice_list=choice_list,
            allow_custom_choices=self.allow_custom_choices,
            einvoice_source=self.einvoice_source,
            regex_pattern=self.regex_pattern,
            regex_replacement=self.regex_replacement,
            auto_link_matching_values=self.auto_link_matching_values,
            sort_order=self.sort_order,
            is_required=self.is_required,
            propagate_to_child_spaces=self.propagate_to_child_spaces,
            is_active=self.is_active,
        )
        RecordAuditEvent(
            tenant=self.tenant,
            actor=self.actor,
            event_type="document_metadata_field.created",
            object_type="documents.DocumentMetadataField",
            object_id=str(metadata_field.id),
            data={
                "space_id": self.space.id,
                "name": metadata_field.name,
                "slug": metadata_field.slug,
                "field_type": metadata_field.field_type,
                "allow_custom_choices": metadata_field.allow_custom_choices,
                "einvoice_source": metadata_field.einvoice_source,
                "uses_ocr_regex": bool(metadata_field.regex_pattern),
                "auto_link_matching_values": (
                    metadata_field.auto_link_matching_values
                ),
                "propagate_to_child_spaces": (
                    metadata_field.propagate_to_child_spaces
                ),
            },
        ).execute()
        return metadata_field


@dataclass(frozen=True)
class UpdateDocumentMetadataField:
    metadata_field: DocumentMetadataField
    name: str
    slug: str
    field_type: str
    help_text: str = ""
    choices: list[str] | None = None
    choice_list: DocumentMetadataChoiceList | None = None
    allow_custom_choices: bool = False
    einvoice_source: str = DocumentMetadataField.EInvoiceSource.NONE
    regex_pattern: str = ""
    regex_replacement: str = ""
    auto_link_matching_values: bool = False
    sort_order: int = 100
    is_required: bool = False
    propagate_to_child_spaces: bool = True
    is_active: bool = True
    actor: get_user_model() | None = None

    @transaction.atomic
    def execute(self) -> DocumentMetadataField:
        self.metadata_field.name = self.name
        self.metadata_field.slug = self.slug
        self.metadata_field.field_type = self.field_type
        self.metadata_field.help_text = self.help_text
        self.metadata_field.choices = self.choices or []
        if self.choice_list and (
            self.choice_list.tenant_id != self.metadata_field.tenant_id
        ):
            raise ValueError("Choice list belongs to a different tenant.")
        choice_list = self.choice_list
        if (
            self.field_type == DocumentMetadataField.FieldType.CHOICE
            and choice_list is None
            and self.choices
        ):
            choice_list = _create_legacy_choice_list(
                tenant=self.metadata_field.tenant,
                name=self.name,
                slug=f"{self.metadata_field.space.slug}-{self.slug}",
                choices=self.choices,
            )
        self.metadata_field.choice_list = (
            choice_list
            if self.field_type == DocumentMetadataField.FieldType.CHOICE
            else None
        )
        self.metadata_field.allow_custom_choices = self.allow_custom_choices
        self.metadata_field.einvoice_source = self.einvoice_source
        self.metadata_field.regex_pattern = self.regex_pattern
        self.metadata_field.regex_replacement = self.regex_replacement
        self.metadata_field.auto_link_matching_values = (
            self.auto_link_matching_values
        )
        self.metadata_field.sort_order = self.sort_order
        self.metadata_field.is_required = self.is_required
        self.metadata_field.propagate_to_child_spaces = self.propagate_to_child_spaces
        self.metadata_field.is_active = self.is_active
        self.metadata_field.save(
            update_fields=[
                "name",
                "slug",
                "field_type",
                "help_text",
                "choices",
                "choice_list",
                "allow_custom_choices",
                "einvoice_source",
                "regex_pattern",
                "regex_replacement",
                "auto_link_matching_values",
                "sort_order",
                "is_required",
                "propagate_to_child_spaces",
                "is_active",
                "updated_at",
            ]
        )
        RecordAuditEvent(
            tenant=self.metadata_field.tenant,
            actor=self.actor,
            event_type="document_metadata_field.updated",
            object_type="documents.DocumentMetadataField",
            object_id=str(self.metadata_field.id),
            data={
                "space_id": self.metadata_field.space_id,
                "name": self.metadata_field.name,
                "slug": self.metadata_field.slug,
                "field_type": self.metadata_field.field_type,
                "allow_custom_choices": self.metadata_field.allow_custom_choices,
                "einvoice_source": self.metadata_field.einvoice_source,
                "uses_ocr_regex": bool(self.metadata_field.regex_pattern),
                "auto_link_matching_values": (
                    self.metadata_field.auto_link_matching_values
                ),
                "propagate_to_child_spaces": (
                    self.metadata_field.propagate_to_child_spaces
                ),
                "is_active": self.metadata_field.is_active,
            },
        ).execute()
        return self.metadata_field


@dataclass(frozen=True)
class DeleteDocumentMetadataField:
    metadata_field: DocumentMetadataField
    target_field: DocumentMetadataField | None = None
    actor: get_user_model() | None = None

    @transaction.atomic
    def execute(self) -> dict[str, int]:
        metadata_field = self.metadata_field
        target_field = self.target_field
        if target_field is not None:
            effective_target_ids = {
                field.id for field in effective_metadata_fields(metadata_field.space)
            }
            if (
                target_field.id == metadata_field.id
                or target_field.tenant_id != metadata_field.tenant_id
                or target_field.id not in effective_target_ids
                or target_field.field_type != metadata_field.field_type
                or (
                    metadata_field.propagate_to_child_spaces
                    and not target_field.propagate_to_child_spaces
                )
                or (
                    metadata_field.field_type
                    == DocumentMetadataField.FieldType.CHOICE
                    and (
                        target_field.choice_list_id is None
                        or target_field.choice_list_id
                        != metadata_field.choice_list_id
                    )
                )
            ):
                raise ValueError("Das gewählte Zielfeld ist nicht kompatibel.")

        tenant = metadata_field.tenant
        field_id = metadata_field.id
        affected_documents = Document.objects.filter(
            tenant=tenant,
            metadata__has_key=metadata_field.slug,
        )
        if metadata_field.propagate_to_child_spaces:
            affected_documents = affected_documents.filter(
                Q(space=metadata_field.space)
                | Q(
                    space__path__startswith=(
                        f"{metadata_field.space.path.rstrip('/')}/"
                    )
                )
            )
        else:
            affected_documents = affected_documents.filter(
                space=metadata_field.space
            )

        migrated_count = 0
        conflict_count = 0
        if target_field is not None:
            pending_updates = []
            updated_at = timezone.now()
            for document in affected_documents.only("id", "metadata").iterator(
                chunk_size=500
            ):
                metadata = dict(document.metadata or {})
                target_value = metadata.get(target_field.slug)
                target_is_empty = target_value in (None, "", [], {})
                if not target_is_empty:
                    conflict_count += 1
                    continue
                metadata[target_field.slug] = metadata.pop(metadata_field.slug)
                document.metadata = metadata
                document.updated_at = updated_at
                pending_updates.append(document)
                migrated_count += 1
                if len(pending_updates) >= 500:
                    Document.objects.bulk_update(
                        pending_updates,
                        ["metadata", "updated_at"],
                        batch_size=500,
                    )
                    pending_updates.clear()
            if pending_updates:
                Document.objects.bulk_update(
                    pending_updates,
                    ["metadata", "updated_at"],
                    batch_size=500,
                )

        field_data = {
            "space_id": metadata_field.space_id,
            "name": metadata_field.name,
            "slug": metadata_field.slug,
            "field_type": metadata_field.field_type,
            "choice_list_id": metadata_field.choice_list_id,
            "workflow_step_count": metadata_field.required_by_workflow_steps.count(),
            "target_field_id": target_field.id if target_field else None,
            "migrated_document_count": migrated_count,
            "conflict_document_count": conflict_count,
        }
        metadata_field.delete()
        RecordAuditEvent(
            tenant=tenant,
            actor=self.actor,
            event_type="document_metadata_field.deleted",
            object_type="documents.DocumentMetadataField",
            object_id=str(field_id),
            data=field_data,
        ).execute()
        return {
            "migrated_document_count": migrated_count,
            "conflict_document_count": conflict_count,
        }


@dataclass(frozen=True)
class AddDocumentMetadataChoice:
    metadata_field: DocumentMetadataField
    value: str
    actor: get_user_model() | None = None

    @transaction.atomic
    def execute(self) -> DocumentMetadataField:
        if self.metadata_field.field_type != DocumentMetadataField.FieldType.CHOICE:
            raise ValueError("Metadata field is not a choice field.")
        if not self.metadata_field.allow_custom_choices:
            raise ValueError("Metadata field does not allow custom choices.")

        value = self.value.strip()
        if not value:
            return self.metadata_field

        if self.metadata_field.choice_list_id:
            existing = self.metadata_field.choice_list.items.filter(
                label__iexact=value,
            ).first()
            if existing is not None:
                if not existing.is_active:
                    existing.is_active = True
                    existing.save(update_fields=["is_active", "updated_at"])
                return self.metadata_field
            DocumentMetadataChoiceItem.objects.create(
                choice_list=self.metadata_field.choice_list,
                value=value,
                label=value,
                sort_order=(
                    self.metadata_field.choice_list.items.aggregate(
                        maximum=Max("sort_order")
                    )["maximum"]
                    or 0
                )
                + 10,
            )
            RecordAuditEvent(
                tenant=self.metadata_field.tenant,
                actor=self.actor,
                event_type="document_metadata_field.choice_added",
                object_type="documents.DocumentMetadataField",
                object_id=str(self.metadata_field.id),
                data={
                    "space_id": self.metadata_field.space_id,
                    "name": self.metadata_field.name,
                    "slug": self.metadata_field.slug,
                    "choice": value,
                },
            ).execute()
            return self.metadata_field

        existing_values = {
            choice.casefold(): choice for choice in self.metadata_field.choices
        }
        if value.casefold() in existing_values:
            return self.metadata_field

        previous_choices = list(self.metadata_field.choices)
        self.metadata_field.choices = [*previous_choices, value]
        self.metadata_field.save(update_fields=["choices", "updated_at"])
        RecordAuditEvent(
            tenant=self.metadata_field.tenant,
            actor=self.actor,
            event_type="document_metadata_field.choice_added",
            object_type="documents.DocumentMetadataField",
            object_id=str(self.metadata_field.id),
            data={
                "space_id": self.metadata_field.space_id,
                "name": self.metadata_field.name,
                "slug": self.metadata_field.slug,
                "choice": value,
                "previous_choices": previous_choices,
            },
        ).execute()
        return self.metadata_field


def _ordered_relation_documents(
    first_document: Document,
    second_document: Document,
) -> tuple[Document, Document]:
    if first_document.id < second_document.id:
        return first_document, second_document
    return second_document, first_document


@dataclass(frozen=True)
class AddDocumentRelation:
    document: Document
    related_document: Document
    actor: get_user_model() | None = None
    automatic_metadata_field: DocumentMetadataField | None = None

    @transaction.atomic
    def execute(self) -> DocumentRelation:
        if self.related_document.tenant_id != self.document.tenant_id:
            raise ValueError("Related document belongs to a different tenant.")
        if self.related_document.id == self.document.id:
            raise ValueError("Document cannot be related to itself.")
        if self.automatic_metadata_field is not None and (
            self.automatic_metadata_field.tenant_id != self.document.tenant_id
        ):
            raise ValueError("Automatic metadata field belongs to another tenant.")

        first_document, second_document = _ordered_relation_documents(
            self.document,
            self.related_document,
        )
        relation, created = DocumentRelation.objects.get_or_create(
            tenant=self.document.tenant,
            first_document=first_document,
            second_document=second_document,
            defaults={
                "created_by": self.actor,
                "automatic_metadata_field": self.automatic_metadata_field,
            },
        )

        RecordAuditEvent(
            tenant=self.document.tenant,
            actor=self.actor,
            event_type=(
                "document_relation.created" if created else "document_relation.exists"
            ),
            object_type="documents.DocumentRelation",
            object_id=str(relation.id),
            data={
                "first_document_id": first_document.id,
                "second_document_id": second_document.id,
                "automatic_metadata_field_id": (
                    self.automatic_metadata_field.id
                    if self.automatic_metadata_field
                    else None
                ),
            },
        ).execute()

        from doksio.workflows.services import RefreshRelationWorkflowTasksForDocument

        RefreshRelationWorkflowTasksForDocument(
            document=self.document,
            actor=self.actor,
        ).execute()
        RefreshRelationWorkflowTasksForDocument(
            document=self.related_document,
            actor=self.actor,
        ).execute()
        return relation


@dataclass(frozen=True)
class RemoveDocumentRelation:
    relation: DocumentRelation
    actor: get_user_model() | None = None

    @transaction.atomic
    def execute(self) -> None:
        tenant = self.relation.tenant
        relation_id = self.relation.id
        first_document_id = self.relation.first_document_id
        second_document_id = self.relation.second_document_id
        self.relation.delete()
        RecordAuditEvent(
            tenant=tenant,
            actor=self.actor,
            event_type="document_relation.removed",
            object_type="documents.DocumentRelation",
            object_id=str(relation_id),
            data={
                "first_document_id": first_document_id,
                "second_document_id": second_document_id,
            },
        ).execute()


@dataclass(frozen=True)
class EnsureDefaultDocumentSpaces:
    tenant: Tenant

    def execute(self) -> dict[str, DocumentSpace]:
        general = CreateDocumentSpace(
            tenant=self.tenant,
            name="Allgemein",
            slug="allgemein",
            space_kind=DocumentSpace.SpaceKind.GENERAL,
        ).execute()
        invoices = CreateDocumentSpace(
            tenant=self.tenant,
            name="Rechnungen",
            slug="rechnungen",
            space_kind=DocumentSpace.SpaceKind.INVOICES,
        ).execute()
        incoming_invoices = CreateDocumentSpace(
            tenant=self.tenant,
            parent=invoices,
            name="Eingangsrechnungen",
            slug="eingangsrechnungen",
            space_kind=DocumentSpace.SpaceKind.INVOICES,
        ).execute()
        outgoing_invoices = CreateDocumentSpace(
            tenant=self.tenant,
            parent=invoices,
            name="Ausgangsrechnungen",
            slug="ausgangsrechnungen",
            space_kind=DocumentSpace.SpaceKind.INVOICES,
        ).execute()
        personnel = CreateDocumentSpace(
            tenant=self.tenant,
            name="Personalakten",
            slug="personalakten",
            space_kind=DocumentSpace.SpaceKind.PERSONNEL,
        ).execute()
        contracts = CreateDocumentSpace(
            tenant=self.tenant,
            name="Verträge",
            slug="vertraege",
            space_kind=DocumentSpace.SpaceKind.CONTRACTS,
        ).execute()

        return {
            "general": general,
            "invoices": invoices,
            "incoming_invoices": incoming_invoices,
            "outgoing_invoices": outgoing_invoices,
            "personnel": personnel,
            "contracts": contracts,
        }


@dataclass(frozen=True)
class CreateDocumentImportBatch:
    tenant: Tenant
    uploaded_files: list[BinaryIO]
    created_by: get_user_model() | None = None
    title: str = ""
    inbox: DocumentInbox | None = None

    @transaction.atomic
    def execute(self) -> DocumentImportBatch:
        if not self.uploaded_files:
            raise ValueError("Mindestens eine Datei ist erforderlich.")
        if self.inbox is not None and self.inbox.tenant_id != self.tenant.id:
            raise ValueError("Posteingang gehört zu einem anderen Tenant.")

        batch = DocumentImportBatch.objects.create(
            tenant=self.tenant,
            title=self.title
            or f"Stapelimport {timezone.localtime(timezone.now()):%d.%m.%Y %H:%M}",
            created_by=self.created_by,
            inbox=self.inbox,
        )

        for uploaded_file in self.uploaded_files:
            original_filename = getattr(uploaded_file, "name", "") or "document"
            content_type = _content_type_for_upload(uploaded_file, original_filename)
            suggested_space, reason, _source = _suggest_upload_space(
                tenant=self.tenant,
                original_filename=original_filename,
            )
            if (
                self.inbox is not None
                and suggested_space is not None
                and not self.inbox.allowed_target_spaces.filter(
                    id=suggested_space.id
                ).exists()
            ):
                suggested_space = None
                reason = ""
            storage_key, byte_size = _save_staged_upload(
                tenant=self.tenant,
                batch=batch,
                uploaded_file=uploaded_file,
            )
            DocumentImportBatchItem.objects.create(
                tenant=self.tenant,
                batch=batch,
                source_storage_key=storage_key,
                original_filename=original_filename,
                content_type=content_type,
                byte_size=byte_size,
                suggested_space=suggested_space,
                target_space=suggested_space,
                suggestion_reason=reason,
            )

        RecordAuditEvent(
            tenant=self.tenant,
            actor=self.created_by,
            event_type="document_import_batch.created",
            object_type="documents.DocumentImportBatch",
            object_id=str(batch.id),
            data={
                "items_count": len(self.uploaded_files),
                "inbox_id": self.inbox.id if self.inbox else None,
            },
        ).execute()
        return batch


@dataclass(frozen=True)
class CreateDocumentInbox:
    tenant: Tenant
    name: str
    slug: str
    description: str = ""
    access_roles: tuple = ()
    allowed_target_spaces: tuple = ()
    is_active: bool = True
    actor: get_user_model() | None = None

    @transaction.atomic
    def execute(self) -> DocumentInbox:
        inbox = DocumentInbox.objects.create(
            tenant=self.tenant,
            name=self.name.strip(),
            slug=slugify(self.slug),
            description=self.description.strip(),
            is_active=self.is_active,
        )
        inbox.access_roles.set(self.access_roles)
        inbox.allowed_target_spaces.set(self.allowed_target_spaces)
        RecordAuditEvent(
            tenant=self.tenant,
            actor=self.actor,
            event_type="document_inbox.created",
            object_type="documents.DocumentInbox",
            object_id=str(inbox.id),
            data={"name": inbox.name, "slug": inbox.slug},
        ).execute()
        return inbox


@dataclass(frozen=True)
class UpdateDocumentInbox:
    inbox: DocumentInbox
    name: str
    slug: str
    description: str = ""
    access_roles: tuple = ()
    allowed_target_spaces: tuple = ()
    is_active: bool = True
    actor: get_user_model() | None = None

    @transaction.atomic
    def execute(self) -> DocumentInbox:
        self.inbox.name = self.name.strip()
        self.inbox.slug = slugify(self.slug)
        self.inbox.description = self.description.strip()
        self.inbox.is_active = self.is_active
        self.inbox.save(
            update_fields=[
                "name",
                "slug",
                "description",
                "is_active",
                "updated_at",
            ]
        )
        self.inbox.access_roles.set(self.access_roles)
        self.inbox.allowed_target_spaces.set(self.allowed_target_spaces)
        RecordAuditEvent(
            tenant=self.inbox.tenant,
            actor=self.actor,
            event_type="document_inbox.updated",
            object_type="documents.DocumentInbox",
            object_id=str(self.inbox.id),
            data={"name": self.inbox.name, "slug": self.inbox.slug},
        ).execute()
        return self.inbox


@dataclass(frozen=True)
class DeleteDocumentInbox:
    inbox: DocumentInbox
    actor: get_user_model() | None = None

    @transaction.atomic
    def execute(self) -> None:
        if self.inbox.batches.filter(status=DocumentImportBatch.Status.OPEN).exists():
            raise ValueError(
                "Ein Posteingang mit offenen Stapeln kann nicht gelöscht werden."
            )
        if self.inbox.import_sources.exists():
            raise ValueError(
                "Der Posteingang wird noch von mindestens einer Importquelle verwendet."
            )
        tenant = self.inbox.tenant
        inbox_id = self.inbox.id
        name = self.inbox.name
        self.inbox.delete()
        RecordAuditEvent(
            tenant=tenant,
            actor=self.actor,
            event_type="document_inbox.deleted",
            object_type="documents.DocumentInbox",
            object_id=str(inbox_id),
            data={"name": name},
        ).execute()


@dataclass(frozen=True)
class FinalizeDocumentImportBatch:
    batch: DocumentImportBatch
    actor: get_user_model() | None = None

    @transaction.atomic
    def execute(self) -> dict[str, int]:
        counts = {
            "imported": 0,
            "duplicates": 0,
            "skipped": 0,
            "errors": 0,
        }
        if self.batch.status == DocumentImportBatch.Status.COMPLETED:
            return counts

        from doksio.ingestion.models import ImportSource

        upload_source = (
            ImportSource.objects.filter(
                tenant=self.batch.tenant,
                source_type=ImportSource.SourceType.UPLOAD,
                is_active=True,
            )
            .order_by("name", "id")
            .first()
        )
        items = self.batch.items.select_related("target_space").filter(
            status__in=[
                DocumentImportBatchItem.Status.STAGED,
                DocumentImportBatchItem.Status.ERROR,
            ],
        )
        for item in items:
            if item.target_space_id is None:
                item.status = DocumentImportBatchItem.Status.ERROR
                item.message = "Bitte eine Dokumentenbox auswählen."
                item.save(update_fields=["status", "message", "updated_at"])
                counts["errors"] += 1
                continue

            try:
                with default_storage.open(item.source_storage_key, "rb") as stored_file:
                    document, _document_file = CreateDocumentFromUpload(
                        tenant=self.batch.tenant,
                        title="",
                        space=item.target_space,
                        file_obj=stored_file,
                        original_filename=item.original_filename,
                        content_type=item.content_type,
                        created_by=self.actor,
                        auto_start_ocr=(
                            upload_source.auto_start_ocr
                            if upload_source is not None
                            else None
                        ),
                        auto_start_workflows=(
                            upload_source.start_workflows
                            if upload_source is not None
                            else True
                        ),
                    ).execute()
            except DuplicateDocumentError as exc:
                item.status = DocumentImportBatchItem.Status.DUPLICATE
                item.imported_document = exc.existing_document
                item.message = "Diese Datei existiert bereits."
                item.save(
                    update_fields=[
                        "status",
                        "imported_document",
                        "message",
                        "updated_at",
                    ],
                )
                counts["duplicates"] += 1
                self._delete_staged_file(item)
            except Exception as exc:
                item.status = DocumentImportBatchItem.Status.ERROR
                item.message = str(exc)
                item.save(update_fields=["status", "message", "updated_at"])
                counts["errors"] += 1
            else:
                item.status = DocumentImportBatchItem.Status.IMPORTED
                item.imported_document = document
                item.message = "Dokument wurde importiert."
                item.save(
                    update_fields=[
                        "status",
                        "imported_document",
                        "message",
                        "updated_at",
                    ],
                )
                counts["imported"] += 1
                self._delete_staged_file(item)

        remaining_open_items = self.batch.items.filter(
            status__in=[
                DocumentImportBatchItem.Status.STAGED,
                DocumentImportBatchItem.Status.ERROR,
            ],
        ).exists()
        if not remaining_open_items:
            self.batch.status = DocumentImportBatch.Status.COMPLETED
            self.batch.completed_at = timezone.now()
            self.batch.save(update_fields=["status", "completed_at", "updated_at"])

        RecordAuditEvent(
            tenant=self.batch.tenant,
            actor=self.actor,
            event_type="document_import_batch.finalized",
            object_type="documents.DocumentImportBatch",
            object_id=str(self.batch.id),
            data=counts,
        ).execute()
        return counts

    def _delete_staged_file(self, item: DocumentImportBatchItem) -> None:
        with suppress(Exception):
            default_storage.delete(item.source_storage_key)


@dataclass(frozen=True)
class DiscardDocumentImportBatch:
    batch: DocumentImportBatch
    actor: get_user_model() | None = None

    @transaction.atomic
    def execute(self) -> DocumentImportBatch:
        if self.batch.status != DocumentImportBatch.Status.OPEN:
            raise ValueError("Nur offene Stapelimporte können verworfen werden.")

        staged_items = list(
            self.batch.items.exclude(
                status__in=[
                    DocumentImportBatchItem.Status.IMPORTED,
                    DocumentImportBatchItem.Status.DUPLICATE,
                ],
            )
        )
        deleted_files = 0
        for item in staged_items:
            if item.source_storage_key:
                with suppress(Exception):
                    default_storage.delete(item.source_storage_key)
                    deleted_files += 1
            item.status = DocumentImportBatchItem.Status.SKIPPED
            item.message = "Stapel wurde verworfen."
            item.save(update_fields=["status", "message", "updated_at"])

        self.batch.status = DocumentImportBatch.Status.DISCARDED
        self.batch.completed_at = timezone.now()
        self.batch.save(update_fields=["status", "completed_at", "updated_at"])

        RecordAuditEvent(
            tenant=self.batch.tenant,
            actor=self.actor,
            event_type="document_import_batch.discarded",
            object_type="documents.DocumentImportBatch",
            object_id=str(self.batch.id),
            data={
                "deleted_files": deleted_files,
                "items_count": len(staged_items),
            },
        ).execute()
        return self.batch


@dataclass(frozen=True)
class DocumentBoxScanOptimizationResult:
    candidates: int = 0
    optimized: int = 0
    skipped: int = 0
    errors: int = 0
    bytes_before: int = 0
    bytes_after: int = 0

    @property
    def saved_bytes(self) -> int:
        return max(self.bytes_before - self.bytes_after, 0)


def _document_box_scan_optimization_documents(
    *,
    tenant: Tenant,
    document_space: DocumentSpace,
    include_children: bool,
):
    documents = Document.objects.filter(
        tenant=tenant,
        status=Document.Status.ACTIVE,
    )
    if include_children:
        return documents.filter(
            Q(space=document_space)
            | Q(space__path__startswith=f"{document_space.path.rstrip('/')}/")
        )
    return documents.filter(space=document_space)


@dataclass(frozen=True)
class CreateDocumentBoxScanOptimizationJob:
    tenant: Tenant
    document_space: DocumentSpace
    include_children: bool = True
    actor: get_user_model() | None = None
    batch_size: int | None = None

    @transaction.atomic
    def execute(self) -> DocumentBoxScanOptimizationJob:
        if self.document_space.tenant_id != self.tenant.id:
            raise ValueError("Document space belongs to a different tenant.")

        documents = _document_box_scan_optimization_documents(
            tenant=self.tenant,
            document_space=self.document_space,
            include_children=self.include_children,
        )
        total_documents = documents.count()
        max_document_id = documents.aggregate(max_id=Max("id"))["max_id"] or 0
        job = DocumentBoxScanOptimizationJob.objects.create(
            tenant=self.tenant,
            document_space=self.document_space,
            include_children=self.include_children,
            total_documents=total_documents,
            max_document_id=max_document_id,
            created_by=self.actor,
            batch_size=self.batch_size
            or getattr(settings, "SCAN_OPTIMIZATION_BATCH_SIZE", 100),
        )
        RecordAuditEvent(
            tenant=self.tenant,
            actor=self.actor,
            event_type="document_box.scan_optimization.started",
            object_type="documents.DocumentBoxScanOptimizationJob",
            object_id=str(job.id),
            data={
                "space_path": self.document_space.path,
                "include_children": self.include_children,
                "total_documents": total_documents,
                "max_document_id": max_document_id,
                "batch_size": job.batch_size,
            },
        ).execute()
        return job


@dataclass(frozen=True)
class ClaimDocumentBoxScanOptimizationJob:
    job_id: int
    lease_token: uuid.UUID
    resume_reason: str = ""

    @transaction.atomic
    def execute(self) -> DocumentBoxScanOptimizationJob | None:
        job = DocumentBoxScanOptimizationJob.objects.select_for_update().get(
            id=self.job_id
        )
        if job.status in {
            DocumentBoxScanOptimizationJob.Status.COMPLETED,
            DocumentBoxScanOptimizationJob.Status.FAILED,
        }:
            return None

        now = timezone.now()
        if (
            job.lease_expires_at is not None
            and job.lease_expires_at > now
            and job.lease_token != self.lease_token
        ):
            return None

        was_running = job.status == DocumentBoxScanOptimizationJob.Status.RUNNING
        job.status = DocumentBoxScanOptimizationJob.Status.RUNNING
        if job.started_at is None:
            job.started_at = now
        job.heartbeat_at = now
        job.lease_token = self.lease_token
        job.lease_expires_at = now + timedelta(
            seconds=getattr(
                settings,
                "SCAN_OPTIMIZATION_LEASE_SECONDS",
                32 * 60,
            )
        )
        job.save(
            update_fields=[
                "status",
                "started_at",
                "heartbeat_at",
                "lease_token",
                "lease_expires_at",
                "updated_at",
            ]
        )
        if was_running and self.resume_reason:
            RecordAuditEvent(
                tenant=job.tenant,
                actor=job.created_by,
                event_type="document_box.scan_optimization.resumed",
                object_type="documents.DocumentBoxScanOptimizationJob",
                object_id=str(job.id),
                data={
                    "space_path": job.document_space.path,
                    "reason": self.resume_reason,
                    "processed_documents": job.processed_documents,
                    "total_documents": job.total_documents,
                },
            ).execute()
        return job


@dataclass
class RunDocumentBoxScanOptimizationBatch:
    job: DocumentBoxScanOptimizationJob
    actor: get_user_model() | None = None
    lease_token: uuid.UUID | None = None
    dpi: int = 300
    min_savings_ratio: float = 0.05

    def execute(self) -> DocumentBoxScanOptimizationJob:
        self.job.refresh_from_db()
        if self.job.status in {
            DocumentBoxScanOptimizationJob.Status.COMPLETED,
            DocumentBoxScanOptimizationJob.Status.FAILED,
        }:
            return self.job

        if self.lease_token is not None and self.job.lease_token != self.lease_token:
            return self.job

        if self.job.document_space.tenant_id != self.job.tenant_id:
            self._mark_failed("Document space belongs to a different tenant.")
            return self.job

        self._mark_running()
        try:
            document_ids = list(self._next_document_ids())
            if not document_ids:
                self._mark_completed()
                return self.job

            pdf_files = self._latest_original_pdf_files(document_ids)
            counters = DocumentBoxScanOptimizationResult()
            for document_id in document_ids:
                document_file = pdf_files.get(document_id)
                if document_file is None:
                    continue
                counters = OptimizeDocumentBoxScans(
                    tenant=self.job.tenant,
                    document_space=self.job.document_space,
                    include_children=self.job.include_children,
                    actor=self.actor or self.job.created_by,
                    dpi=self.dpi,
                    min_savings_ratio=self.min_savings_ratio,
                )._optimize_one(document_file, counters)

            self._store_progress(
                processed_count=len(document_ids),
                last_document_id=max(document_ids),
                counters=counters,
            )
        except Exception as error:
            self._mark_failed(str(error))
            return self.job

        self.job.refresh_from_db()
        if self.job.processed_documents >= self.job.total_documents:
            self._mark_completed()
        else:
            self._release_lease()
        return self.job

    def _next_document_ids(self):
        return (
            _document_box_scan_optimization_documents(
                tenant=self.job.tenant,
                document_space=self.job.document_space,
                include_children=self.job.include_children,
            )
            .filter(id__gt=self.job.last_document_id)
            .filter(id__lte=self.job.max_document_id)
            .order_by("id")
            .values_list("id", flat=True)[: self.job.batch_size]
        )

    def _latest_original_pdf_files(
        self, document_ids: list[int]
    ) -> dict[int, DocumentFile]:
        files = (
            DocumentFile.objects.filter(
                tenant=self.job.tenant,
                document_id__in=document_ids,
                file_kind=DocumentFile.Kind.ORIGINAL,
                content_type="application/pdf",
            )
            .order_by("document_id", "-version", "-created_at", "-id")
            .select_related("tenant", "document")
        )
        latest_files = {}
        for document_file in files:
            latest_files.setdefault(document_file.document_id, document_file)
        return latest_files

    @transaction.atomic
    def _mark_running(self) -> None:
        if self.job.status == DocumentBoxScanOptimizationJob.Status.QUEUED:
            self.job.status = DocumentBoxScanOptimizationJob.Status.RUNNING
            self.job.started_at = timezone.now()
            self.job.save(update_fields=["status", "started_at", "updated_at"])

    @transaction.atomic
    def _store_progress(
        self,
        *,
        processed_count: int,
        last_document_id: int,
        counters: DocumentBoxScanOptimizationResult,
    ) -> None:
        self.job.processed_documents += processed_count
        self.job.last_document_id = last_document_id
        self.job.candidates += counters.candidates
        self.job.optimized += counters.optimized
        self.job.skipped += counters.skipped
        self.job.errors += counters.errors
        self.job.bytes_before += counters.bytes_before
        self.job.bytes_after += counters.bytes_after
        self.job.heartbeat_at = timezone.now()
        self.job.save(
            update_fields=[
                "processed_documents",
                "last_document_id",
                "candidates",
                "optimized",
                "skipped",
                "errors",
                "bytes_before",
                "bytes_after",
                "heartbeat_at",
                "updated_at",
            ]
        )

    @transaction.atomic
    def _release_lease(self) -> None:
        self.job.heartbeat_at = timezone.now()
        self.job.lease_token = None
        self.job.lease_expires_at = None
        self.job.save(
            update_fields=[
                "heartbeat_at",
                "lease_token",
                "lease_expires_at",
                "updated_at",
            ]
        )

    @transaction.atomic
    def _mark_completed(self) -> None:
        self.job.status = DocumentBoxScanOptimizationJob.Status.COMPLETED
        self.job.completed_at = timezone.now()
        self.job.heartbeat_at = self.job.completed_at
        self.job.lease_token = None
        self.job.lease_expires_at = None
        self.job.save(
            update_fields=[
                "status",
                "completed_at",
                "heartbeat_at",
                "lease_token",
                "lease_expires_at",
                "updated_at",
            ]
        )
        RecordAuditEvent(
            tenant=self.job.tenant,
            actor=self.actor or self.job.created_by,
            event_type="document_box.scan_optimization.completed",
            object_type="documents.DocumentBoxScanOptimizationJob",
            object_id=str(self.job.id),
            data={
                "space_path": self.job.document_space.path,
                "include_children": self.job.include_children,
                "total_documents": self.job.total_documents,
                "processed_documents": self.job.processed_documents,
                "candidates": self.job.candidates,
                "optimized": self.job.optimized,
                "skipped": self.job.skipped,
                "errors": self.job.errors,
                "bytes_before": self.job.bytes_before,
                "bytes_after": self.job.bytes_after,
                "saved_bytes": self.job.saved_bytes,
            },
        ).execute()

    @transaction.atomic
    def _mark_failed(self, message: str) -> None:
        self.job.status = DocumentBoxScanOptimizationJob.Status.FAILED
        self.job.error_message = message
        self.job.completed_at = timezone.now()
        self.job.heartbeat_at = self.job.completed_at
        self.job.lease_token = None
        self.job.lease_expires_at = None
        self.job.save(
            update_fields=[
                "status",
                "error_message",
                "completed_at",
                "heartbeat_at",
                "lease_token",
                "lease_expires_at",
                "updated_at",
            ]
        )
        RecordAuditEvent(
            tenant=self.job.tenant,
            actor=self.actor or self.job.created_by,
            event_type="document_box.scan_optimization.failed",
            object_type="documents.DocumentBoxScanOptimizationJob",
            object_id=str(self.job.id),
            data={
                "space_path": self.job.document_space.path,
                "error": message,
            },
        ).execute()


def _document_box_title_refresh_documents(
    *,
    tenant: Tenant,
    document_space: DocumentSpace,
    include_children: bool,
):
    documents = Document.objects.filter(
        tenant=tenant,
        status=Document.Status.ACTIVE,
    )
    if include_children:
        return documents.filter(
            Q(space=document_space)
            | Q(space__path__startswith=f"{document_space.path.rstrip('/')}/")
        )
    return documents.filter(space=document_space)


@dataclass(frozen=True)
class CreateDocumentBoxTitleRefreshJob:
    tenant: Tenant
    document_space: DocumentSpace
    include_children: bool = True
    actor: get_user_model() | None = None
    batch_size: int | None = None

    @transaction.atomic
    def execute(self) -> DocumentBoxTitleRefreshJob:
        if self.document_space.tenant_id != self.tenant.id:
            raise ValueError("Document space belongs to a different tenant.")

        documents = _document_box_title_refresh_documents(
            tenant=self.tenant,
            document_space=self.document_space,
            include_children=self.include_children,
        )
        total_documents = documents.count()
        max_document_id = documents.aggregate(max_id=Max("id"))["max_id"] or 0
        space_ids = list(
            documents.order_by().values_list("space_id", flat=True).distinct()
        )
        rules = list(
            DocumentTitleRule.objects.filter(tenant=self.tenant).prefetch_related(
                "document_spaces"
            )
        )
        default_policy = next(
            (rule.as_policy() for rule in rules if rule.is_default),
            None,
        )
        rules_by_space = {}
        for rule in rules:
            if rule.is_default:
                continue
            for document_space in rule.document_spaces.all():
                rules_by_space[document_space.id] = rule.as_policy()
        rule_snapshot = {
            str(space_id): rules_by_space.get(space_id)
            or default_policy
            or {
                "strategy": DocumentTitleRule.Strategy.AUTOMATIC,
                "regex_search": "",
                "regex_replace": "",
                "einvoice_format": DEFAULT_EINVOICE_TITLE_FORMAT,
                "fallback_strategy": DocumentTitleRule.FallbackStrategy.AUTOMATIC,
                "invoice_ocr_format": DEFAULT_INVOICE_OCR_TITLE_FORMAT,
                "invoice_ocr_fallback_strategy": (
                    DocumentTitleRule.InvoiceOcrFallbackStrategy.AUTOMATIC
                ),
            }
            for space_id in space_ids
        }
        job = DocumentBoxTitleRefreshJob.objects.create(
            tenant=self.tenant,
            document_space=self.document_space,
            include_children=self.include_children,
            total_documents=total_documents,
            max_document_id=max_document_id,
            created_by=self.actor,
            rule_snapshot=rule_snapshot,
            batch_size=self.batch_size
            or getattr(settings, "TITLE_REFRESH_BATCH_SIZE", 100),
        )
        RecordAuditEvent(
            tenant=self.tenant,
            actor=self.actor,
            event_type="document_box.title_refresh.started",
            object_type="documents.DocumentBoxTitleRefreshJob",
            object_id=str(job.id),
            data={
                "space_path": self.document_space.path,
                "include_children": self.include_children,
                "total_documents": total_documents,
                "max_document_id": max_document_id,
                "batch_size": job.batch_size,
                "rule_snapshot": rule_snapshot,
            },
        ).execute()
        return job


@dataclass(frozen=True)
class ClaimDocumentBoxTitleRefreshJob:
    job_id: int
    lease_token: uuid.UUID
    resume_reason: str = ""

    @transaction.atomic
    def execute(self) -> DocumentBoxTitleRefreshJob | None:
        job = DocumentBoxTitleRefreshJob.objects.select_for_update().get(id=self.job_id)
        if job.status in {
            DocumentBoxTitleRefreshJob.Status.COMPLETED,
            DocumentBoxTitleRefreshJob.Status.FAILED,
        }:
            return None

        now = timezone.now()
        if (
            job.lease_expires_at is not None
            and job.lease_expires_at > now
            and job.lease_token != self.lease_token
        ):
            return None

        was_running = job.status == DocumentBoxTitleRefreshJob.Status.RUNNING
        job.status = DocumentBoxTitleRefreshJob.Status.RUNNING
        if job.started_at is None:
            job.started_at = now
        job.heartbeat_at = now
        job.lease_token = self.lease_token
        job.lease_expires_at = now + timedelta(
            seconds=getattr(settings, "TITLE_REFRESH_LEASE_SECONDS", 10 * 60)
        )
        job.save(
            update_fields=[
                "status",
                "started_at",
                "heartbeat_at",
                "lease_token",
                "lease_expires_at",
                "updated_at",
            ]
        )
        if was_running and self.resume_reason:
            RecordAuditEvent(
                tenant=job.tenant,
                actor=job.created_by,
                event_type="document_box.title_refresh.resumed",
                object_type="documents.DocumentBoxTitleRefreshJob",
                object_id=str(job.id),
                data={
                    "space_path": job.document_space.path,
                    "reason": self.resume_reason,
                    "processed_documents": job.processed_documents,
                    "total_documents": job.total_documents,
                },
            ).execute()
        return job


@dataclass
class RunDocumentBoxTitleRefreshBatch:
    job: DocumentBoxTitleRefreshJob
    actor: get_user_model() | None = None
    lease_token: uuid.UUID | None = None

    def execute(self) -> DocumentBoxTitleRefreshJob:
        self.job.refresh_from_db()
        if self.job.status in {
            DocumentBoxTitleRefreshJob.Status.COMPLETED,
            DocumentBoxTitleRefreshJob.Status.FAILED,
        }:
            return self.job
        if self.lease_token is not None and self.job.lease_token != self.lease_token:
            return self.job
        if self.job.document_space.tenant_id != self.job.tenant_id:
            self._mark_failed("Document space belongs to a different tenant.")
            return self.job

        self._mark_running()
        try:
            document_ids = list(self._next_document_ids())
            if not document_ids:
                self._mark_completed()
                return self.job
            documents = list(
                Document.objects.filter(
                    tenant=self.job.tenant,
                    id__in=document_ids,
                ).select_related("space")
            )
            updated_documents, unchanged, errors = self._refresh_titles(documents)
            if updated_documents:
                now = timezone.now()
                for document in updated_documents:
                    document.updated_at = now
                with transaction.atomic():
                    Document.objects.bulk_update(
                        updated_documents,
                        ["title", "title_source", "updated_at"],
                    )
                    from doksio.search.services import RefreshDocumentSearchTitles

                    RefreshDocumentSearchTitles(
                        documents=updated_documents,
                    ).execute()
            self._store_progress(
                processed_count=len(document_ids),
                last_document_id=max(document_ids),
                updated_count=len(updated_documents),
                unchanged_count=unchanged,
                error_count=errors,
            )
        except Exception as error:
            self._mark_failed(str(error))
            return self.job

        self.job.refresh_from_db()
        if self.job.processed_documents >= self.job.total_documents:
            self._mark_completed()
        else:
            self._release_lease()
        return self.job

    def _next_document_ids(self):
        return (
            _document_box_title_refresh_documents(
                tenant=self.job.tenant,
                document_space=self.job.document_space,
                include_children=self.job.include_children,
            )
            .filter(id__gt=self.job.last_document_id)
            .filter(id__lte=self.job.max_document_id)
            .order_by("id")
            .values_list("id", flat=True)[: self.job.batch_size]
        )

    def _refresh_titles(
        self,
        documents: list[Document],
    ) -> tuple[list[Document], int, int]:
        from doksio.ocr.models import OcrJob
        from doksio.ocr.services import title_from_ocr_policy

        document_ids = [document.id for document in documents]
        original_files = DocumentFile.objects.filter(
            tenant=self.job.tenant,
            document_id__in=document_ids,
            file_kind=DocumentFile.Kind.ORIGINAL,
        ).order_by("document_id", "-version", "-created_at", "-id")
        filenames = {}
        for document_file in original_files:
            filenames.setdefault(
                document_file.document_id,
                document_file.original_filename,
            )

        ocr_jobs = (
            OcrJob.objects.filter(
                tenant=self.job.tenant,
                document_file__document_id__in=document_ids,
                status=OcrJob.Status.SUCCEEDED,
            )
            .exclude(extracted_text="")
            .select_related("document_file")
            .order_by(
                "document_file__document_id",
                "-completed_at",
                "-created_at",
                "-id",
            )
        )
        ocr_texts = {}
        for ocr_job in ocr_jobs:
            ocr_texts.setdefault(
                ocr_job.document_file.document_id,
                ocr_job.extracted_text,
            )

        updated_documents = []
        unchanged = 0
        errors = 0
        for document in documents:
            try:
                policy = self.job.rule_snapshot.get(str(document.space_id), {})
                title, title_source = self._title_for_document(
                    document=document,
                    policy=policy,
                    ocr_text=ocr_texts.get(document.id, ""),
                    original_filename=filenames.get(document.id, ""),
                    title_from_ocr_policy=title_from_ocr_policy,
                )
                if document.title == title and document.title_source == title_source:
                    unchanged += 1
                    continue
                document.title = title
                document.title_source = title_source
                updated_documents.append(document)
            except Exception:
                errors += 1
        return updated_documents, unchanged, errors

    @staticmethod
    def _title_for_document(
        *,
        document: Document,
        policy: dict[str, str],
        ocr_text: str,
        original_filename: str,
        title_from_ocr_policy,
    ) -> tuple[str, str]:
        strategy = policy.get(
            "strategy",
            DocumentTitleRule.Strategy.AUTOMATIC,
        )
        einvoice_title = None
        if strategy == DocumentTitleRule.Strategy.AUTOMATIC and document.einvoice_data:
            einvoice_title = title_from_einvoice_data(
                document.einvoice_data,
                DEFAULT_EINVOICE_TITLE_FORMAT,
            )
        elif strategy == DocumentTitleRule.Strategy.EINVOICE:
            einvoice_title = title_from_einvoice_data(
                document.einvoice_data,
                policy.get("einvoice_format", DEFAULT_EINVOICE_TITLE_FORMAT),
            )
        if einvoice_title:
            return einvoice_title, Document.TitleSource.EINVOICE

        ocr_title = title_from_ocr_policy(ocr_text, policy)
        if ocr_title:
            return ocr_title, Document.TitleSource.OCR

        fallback_title = _fallback_title_from_filename(original_filename)
        if not original_filename and document.title:
            fallback_title = document.title
        return fallback_title, Document.TitleSource.FILENAME

    @transaction.atomic
    def _mark_running(self) -> None:
        if self.job.status == DocumentBoxTitleRefreshJob.Status.QUEUED:
            self.job.status = DocumentBoxTitleRefreshJob.Status.RUNNING
            self.job.started_at = timezone.now()
            self.job.save(update_fields=["status", "started_at", "updated_at"])

    @transaction.atomic
    def _store_progress(
        self,
        *,
        processed_count: int,
        last_document_id: int,
        updated_count: int,
        unchanged_count: int,
        error_count: int,
    ) -> None:
        self.job.processed_documents += processed_count
        self.job.last_document_id = last_document_id
        self.job.updated_titles += updated_count
        self.job.unchanged_titles += unchanged_count
        self.job.errors += error_count
        self.job.heartbeat_at = timezone.now()
        self.job.save(
            update_fields=[
                "processed_documents",
                "last_document_id",
                "updated_titles",
                "unchanged_titles",
                "errors",
                "heartbeat_at",
                "updated_at",
            ]
        )

    @transaction.atomic
    def _release_lease(self) -> None:
        self.job.heartbeat_at = timezone.now()
        self.job.lease_token = None
        self.job.lease_expires_at = None
        self.job.save(
            update_fields=[
                "heartbeat_at",
                "lease_token",
                "lease_expires_at",
                "updated_at",
            ]
        )

    @transaction.atomic
    def _mark_completed(self) -> None:
        self.job.status = DocumentBoxTitleRefreshJob.Status.COMPLETED
        self.job.completed_at = timezone.now()
        self.job.heartbeat_at = self.job.completed_at
        self.job.lease_token = None
        self.job.lease_expires_at = None
        self.job.save(
            update_fields=[
                "status",
                "completed_at",
                "heartbeat_at",
                "lease_token",
                "lease_expires_at",
                "updated_at",
            ]
        )
        RecordAuditEvent(
            tenant=self.job.tenant,
            actor=self.actor or self.job.created_by,
            event_type="document_box.title_refresh.completed",
            object_type="documents.DocumentBoxTitleRefreshJob",
            object_id=str(self.job.id),
            data={
                "space_path": self.job.document_space.path,
                "include_children": self.job.include_children,
                "total_documents": self.job.total_documents,
                "processed_documents": self.job.processed_documents,
                "updated_titles": self.job.updated_titles,
                "unchanged_titles": self.job.unchanged_titles,
                "errors": self.job.errors,
            },
        ).execute()

    @transaction.atomic
    def _mark_failed(self, message: str) -> None:
        self.job.status = DocumentBoxTitleRefreshJob.Status.FAILED
        self.job.error_message = message
        self.job.completed_at = timezone.now()
        self.job.heartbeat_at = self.job.completed_at
        self.job.lease_token = None
        self.job.lease_expires_at = None
        self.job.save(
            update_fields=[
                "status",
                "error_message",
                "completed_at",
                "heartbeat_at",
                "lease_token",
                "lease_expires_at",
                "updated_at",
            ]
        )
        RecordAuditEvent(
            tenant=self.job.tenant,
            actor=self.actor or self.job.created_by,
            event_type="document_box.title_refresh.failed",
            object_type="documents.DocumentBoxTitleRefreshJob",
            object_id=str(self.job.id),
            data={
                "space_path": self.job.document_space.path,
                "error": message,
            },
        ).execute()


@dataclass(frozen=True)
class OptimizeDocumentBoxScans:
    tenant: Tenant
    document_space: DocumentSpace
    include_children: bool = True
    actor: get_user_model() | None = None
    dpi: int = 300
    min_savings_ratio: float = 0.05

    def execute(self) -> DocumentBoxScanOptimizationResult:
        if self.document_space.tenant_id != self.tenant.id:
            raise ValueError("Document space belongs to a different tenant.")

        result = DocumentBoxScanOptimizationResult()
        for document in self._documents():
            document_file = (
                document.files.filter(
                    file_kind=DocumentFile.Kind.ORIGINAL,
                    content_type="application/pdf",
                )
                .order_by("-version", "-created_at", "-id")
                .first()
            )
            if document_file is None:
                continue
            result = self._optimize_one(document_file, result)

        RecordAuditEvent(
            tenant=self.tenant,
            actor=self.actor,
            event_type="document_box.scan_optimization.completed",
            object_type="documents.DocumentSpace",
            object_id=str(self.document_space.id),
            data={
                "space_path": self.document_space.path,
                "include_children": self.include_children,
                "candidates": result.candidates,
                "optimized": result.optimized,
                "skipped": result.skipped,
                "errors": result.errors,
                "bytes_before": result.bytes_before,
                "bytes_after": result.bytes_after,
                "saved_bytes": result.saved_bytes,
            },
        ).execute()
        return result

    def _documents(self):
        return _document_box_scan_optimization_documents(
            tenant=self.tenant,
            document_space=self.document_space,
            include_children=self.include_children,
        )

    def _optimize_one(
        self,
        document_file: DocumentFile,
        result: DocumentBoxScanOptimizationResult,
    ) -> DocumentBoxScanOptimizationResult:
        result = DocumentBoxScanOptimizationResult(
            candidates=result.candidates + 1,
            optimized=result.optimized,
            skipped=result.skipped,
            errors=result.errors,
            bytes_before=result.bytes_before + document_file.byte_size,
            bytes_after=result.bytes_after + document_file.byte_size,
        )
        try:
            optimized_pdf = _optimize_scanned_pdf_bytes(document_file, dpi=self.dpi)
        except Exception:
            return DocumentBoxScanOptimizationResult(
                candidates=result.candidates,
                optimized=result.optimized,
                skipped=result.skipped,
                errors=result.errors + 1,
                bytes_before=result.bytes_before,
                bytes_after=result.bytes_after,
            )

        if optimized_pdf is None:
            return DocumentBoxScanOptimizationResult(
                candidates=result.candidates,
                optimized=result.optimized,
                skipped=result.skipped + 1,
                errors=result.errors,
                bytes_before=result.bytes_before,
                bytes_after=result.bytes_after,
            )

        if len(optimized_pdf) >= document_file.byte_size * (1 - self.min_savings_ratio):
            return DocumentBoxScanOptimizationResult(
                candidates=result.candidates,
                optimized=result.optimized,
                skipped=result.skipped + 1,
                errors=result.errors,
                bytes_before=result.bytes_before,
                bytes_after=result.bytes_after,
            )

        self._replace_storage(document_file, optimized_pdf)
        return DocumentBoxScanOptimizationResult(
            candidates=result.candidates,
            optimized=result.optimized + 1,
            skipped=result.skipped,
            errors=result.errors,
            bytes_before=result.bytes_before,
            bytes_after=(
                result.bytes_after - document_file.byte_size + len(optimized_pdf)
            ),
        )

    def _replace_storage(
        self,
        document_file: DocumentFile,
        optimized_pdf: bytes,
    ) -> None:
        old_storage_key = document_file.storage_key
        new_storage_key = f"{old_storage_key}.optimized-{uuid.uuid4().hex}.pdf"
        saved_storage_key = default_storage.save(
            new_storage_key,
            ContentFile(optimized_pdf),
        )
        viewer_settings = dict(document_file.viewer_settings or {})
        viewer_settings["scan_optimized_at"] = timezone.now().isoformat()
        viewer_settings["scan_optimized_from_bytes"] = document_file.byte_size
        viewer_settings["scan_optimized_to_bytes"] = len(optimized_pdf)
        sha256 = hashlib.sha256(optimized_pdf).hexdigest()
        DocumentFile.objects.filter(id=document_file.id).update(
            storage_key=saved_storage_key,
            byte_size=len(optimized_pdf),
            sha256=sha256,
            viewer_settings=viewer_settings,
        )
        RecordAuditEvent(
            tenant=document_file.tenant,
            actor=self.actor,
            event_type="document_file.scan_optimized",
            object_type="documents.DocumentFile",
            object_id=str(document_file.id),
            data={
                "document_id": document_file.document_id,
                "old_storage_key": old_storage_key,
                "new_storage_key": saved_storage_key,
                "bytes_before": document_file.byte_size,
                "bytes_after": len(optimized_pdf),
                "sha256": sha256,
            },
        ).execute()
        transaction.on_commit(lambda: default_storage.delete(old_storage_key))


def _optimize_scanned_pdf_bytes(
    document_file: DocumentFile,
    *,
    dpi: int,
) -> bytes | None:
    try:
        import pypdfium2 as pdfium
    except ImportError:
        return None

    with default_storage.open(document_file.storage_key, "rb") as stored_file:
        pdf_bytes = stored_file.read()

    pdf = pdfium.PdfDocument(pdf_bytes)
    pages = []
    try:
        if len(pdf) == 0:
            return None
        for page_index in range(len(pdf)):
            page = pdf[page_index]
            try:
                if _pdf_page_has_embedded_text(page):
                    return None
                bitmap = page.render(scale=dpi / 72)
                image = bitmap.to_pil().convert("L")
                if not _is_scanned_bilevel_render(image):
                    return None
                pages.append(
                    image.point(lambda value: 255 if value > 180 else 0, "1").copy()
                )
            finally:
                page.close()
    finally:
        pdf.close()

    if not pages:
        return None

    output = SpooledTemporaryFile(max_size=10 * 1024 * 1024)  # noqa: SIM115
    try:
        first_page, *remaining_pages = pages
        first_page.save(
            output,
            format="PDF",
            save_all=True,
            append_images=remaining_pages,
            resolution=dpi,
        )
        output.seek(0)
        return output.read()
    finally:
        output.close()


def _pdf_page_has_embedded_text(page) -> bool:
    with suppress(Exception):
        text_page = page.get_textpage()
        try:
            char_count = text_page.count_chars()
            return bool(text_page.get_text_range(0, char_count).strip())
        finally:
            text_page.close()
    return False


def _is_scanned_bilevel_render(image) -> bool:
    histogram = image.histogram()
    total = sum(histogram) or 1
    blackish = sum(histogram[:48])
    whiteish = sum(histogram[208:])
    # Scanner shadows and lightly tinted paper can occupy several percent of an
    # otherwise monochrome business document. At 92 percent, photographs still
    # remain far outside the accepted range while typical delivery-note scans
    # can use compact CCITT Group 4 compression.
    return (blackish + whiteish) / total >= 0.92


def pdf_page_count(document_file: DocumentFile) -> int:
    if document_file.content_type != "application/pdf":
        return 0

    try:
        import pypdfium2 as pdfium
    except ImportError:
        return 0

    with default_storage.open(document_file.storage_key, "rb") as stored_file:
        pdf_bytes = stored_file.read()

    pdf = pdfium.PdfDocument(pdf_bytes)
    try:
        return len(pdf)
    finally:
        pdf.close()


def _extract_pdf_pages(
    *,
    source_file: DocumentFile,
    start_page: int,
    end_page: int,
) -> bytes:
    try:
        import pypdfium2 as pdfium
    except ImportError as exc:
        raise ValueError("PDF-Aufteilung ist nicht verfügbar.") from exc

    with default_storage.open(source_file.storage_key, "rb") as stored_file:
        pdf_bytes = stored_file.read()

    source_pdf = pdfium.PdfDocument(pdf_bytes)
    target_pdf = pdfium.PdfDocument.new()
    try:
        page_count = len(source_pdf)
        if start_page < 1 or end_page < start_page or end_page > page_count:
            raise ValueError("Ungültiger Seitenbereich.")
        target_pdf.import_pages(
            source_pdf,
            pages=list(range(start_page - 1, end_page)),
        )
        output = io.BytesIO()
        target_pdf.save(output)
        return output.getvalue()
    finally:
        target_pdf.close()
        source_pdf.close()


@dataclass(frozen=True)
class CreateDocumentFromUpload:
    tenant: Tenant
    title: str
    space: DocumentSpace
    file_obj: BinaryIO
    original_filename: str
    content_type: str
    created_by: get_user_model() | None = None
    auto_start_ocr: bool | None = None
    auto_extract_einvoice: bool = True
    auto_start_workflows: bool = True
    document_date: date | None = None
    allowed_duplicate_document_ids: tuple[int, ...] = ()

    def execute(self) -> tuple[Document, DocumentFile]:
        if self.space.tenant_id != self.tenant.id:
            raise ValueError("Document space belongs to a different tenant.")

        prepared_file, prepared_filename, prepared_content_type = (
            _prepare_upload_file_for_storage(
                file_obj=self.file_obj,
                original_filename=self.original_filename,
                content_type=self.content_type,
            )
        )
        try:
            with SpooledTemporaryFile(max_size=10 * 1024 * 1024) as buffered_file:
                sha256, byte_size = _buffer_and_hash_file(prepared_file, buffered_file)
                existing_file = (
                    DocumentFile.objects.select_related("document", "document__space")
                    .filter(
                        tenant=self.tenant,
                        file_kind=DocumentFile.Kind.ORIGINAL,
                        sha256=sha256,
                        byte_size=byte_size,
                    )
                    .order_by("created_at", "id")
                    .first()
                )
                duplicate_is_allowed = bool(
                    existing_file is not None
                    and existing_file.document_id
                    in self.allowed_duplicate_document_ids
                )
                if existing_file is not None and not duplicate_is_allowed:
                    RecordAuditEvent(
                        tenant=self.tenant,
                        actor=self.created_by,
                        event_type="document_duplicate.detected",
                        object_type="documents.DocumentFile",
                        object_id=str(existing_file.id),
                        data={
                            "existing_document_id": existing_file.document_id,
                            "existing_document_title": existing_file.document.title,
                            "existing_space_path": existing_file.document.space.path,
                            "sha256": sha256,
                            "byte_size": byte_size,
                            "original_filename": prepared_filename,
                        },
                    ).execute()
                    raise DuplicateDocumentError(existing_file)

                buffered_file.seek(0)
                return self._create_document(
                    buffered_file,
                    original_filename=prepared_filename,
                    content_type=prepared_content_type,
                )
        finally:
            if prepared_file is not self.file_obj and hasattr(prepared_file, "close"):
                prepared_file.close()

    @transaction.atomic
    def _create_document(
        self,
        file_obj: BinaryIO,
        *,
        original_filename: str,
        content_type: str,
    ) -> tuple[Document, DocumentFile]:
        title = self.title.strip()
        title_source = Document.TitleSource.MANUAL
        if not title:
            title = _fallback_title_from_filename(original_filename)
            title_source = Document.TitleSource.FILENAME

        document = Document.objects.create(
            tenant=self.tenant,
            space=self.space,
            title=title,
            title_source=title_source,
            document_date=self.document_date,
            created_by=self.created_by,
        )
        RecordAuditEvent(
            tenant=self.tenant,
            actor=self.created_by,
            event_type="document.created",
            object_type="documents.Document",
            object_id=str(document.id),
            data={
                "title": document.title,
                "title_source": document.title_source,
                "space_id": self.space.id,
                "space_path": self.space.path,
            },
        ).execute()

        document_file = StoreImmutableFile(
            tenant=self.tenant,
            document=document,
            file_obj=file_obj,
            original_filename=original_filename,
            content_type=content_type,
            created_by=self.created_by,
        ).execute()

        create_thumbnail_for_document_file(
            document_file,
            actor=self.created_by,
        )
        create_preview_for_document_file(
            document_file,
            actor=self.created_by,
        )

        if self.auto_extract_einvoice:
            self._attach_einvoice_data(document=document, document_file=document_file)

        should_auto_start_ocr = (
            getattr(settings, "OCR_AUTO_START_ON_UPLOAD", True)
            if self.auto_start_ocr is None
            else self.auto_start_ocr
        )
        from doksio.documents.office_conversion import (
            StartOfficeConversion,
            supports_office_conversion,
        )

        if supports_office_conversion(document_file.content_type):
            transaction.on_commit(
                lambda: StartOfficeConversion(
                    source_file=document_file,
                    actor=self.created_by,
                    auto_start_ocr=should_auto_start_ocr,
                ).execute()
            )
        elif should_auto_start_ocr:
            from doksio.ocr.services import (
                StartOcrForDocumentFile,
                supports_ocr_content_type,
            )

            if supports_ocr_content_type(document_file.content_type):
                transaction.on_commit(
                    lambda: StartOcrForDocumentFile(
                        document_file=document_file,
                        actor=self.created_by,
                    ).execute()
                )

        if self.auto_start_workflows:
            from doksio.workflows.services import StartMatchingWorkflowsForDocument

            transaction.on_commit(
                lambda: StartMatchingWorkflowsForDocument(
                    document=document,
                    actor=self.created_by,
                ).execute()
            )

        _schedule_search_index_rebuild(document)
        return document, document_file

    def _attach_einvoice_data(
        self,
        document: Document,
        document_file: DocumentFile,
    ) -> None:
        from doksio.einvoices.zugferd import (
            XML_INVOICE_CONTENT_TYPES,
            extract_einvoice_from_file,
        )

        if document_file.content_type not in XML_INVOICE_CONTENT_TYPES | {
            "application/pdf"
        }:
            return

        try:
            with default_storage.open(document_file.storage_key, "rb") as stored_file:
                extracted_invoice = extract_einvoice_from_file(
                    stored_file, document_file.content_type, document_file.original_filename
                )
        except Exception:
            return

        if extracted_invoice is None:
            return

        metadata_from_einvoice = _metadata_from_einvoice(
            space=document.space,
            einvoice_data=extracted_invoice.data,
        )
        document.einvoice_data = extracted_invoice.data
        title_policy = resolve_document_title_policy(document.space)
        title_from_einvoice = None
        if title_policy["strategy"] == DocumentTitleRule.Strategy.AUTOMATIC:
            title_from_einvoice = title_from_einvoice_data(
                extracted_invoice.data,
                DEFAULT_EINVOICE_TITLE_FORMAT,
            )
        elif title_policy["strategy"] == DocumentTitleRule.Strategy.EINVOICE:
            title_from_einvoice = title_from_einvoice_data(
                extracted_invoice.data,
                title_policy["einvoice_format"],
            )
        update_fields = ["einvoice_data", "metadata", "updated_at"]
        if title_from_einvoice and document.title_source != Document.TitleSource.MANUAL:
            document.title = title_from_einvoice
            document.title_source = Document.TitleSource.EINVOICE
            update_fields.extend(["title", "title_source"])
        if metadata_from_einvoice:
            document.metadata = {
                **document.metadata,
                **metadata_from_einvoice,
            }
        document.save(update_fields=update_fields)
        from doksio.einvoices.catalog import index_invoice

        index_invoice(document, extracted_invoice)
        ReconcileAutomaticMetadataRelations(
            document=document,
            actor=self.created_by,
        ).execute()
        RecordAuditEvent(
            tenant=self.tenant,
            actor=self.created_by,
            event_type="document_einvoice.detected",
            object_type="documents.Document",
            object_id=str(document.id),
            data={
                "document_id": document.id,
                "source_filename": extracted_invoice.source_filename,
                "syntax": extracted_invoice.data.get("syntax", ""),
                "profile": extracted_invoice.data.get("profile", ""),
                "invoice_number": extracted_invoice.data.get("invoice_number", ""),
                "title": title_from_einvoice,
                "metadata": metadata_from_einvoice,
            },
        ).execute()


@dataclass(frozen=True)
class DocumentSplitPart:
    start_page: int
    end_page: int
    target_space: DocumentSpace
    title: str = ""


@dataclass(frozen=True)
class SplitPdfDocument:
    document: Document
    source_file: DocumentFile
    parts: list[DocumentSplitPart]
    keep_original: bool = True
    actor: get_user_model() | None = None

    @transaction.atomic
    def execute(self) -> list[Document]:
        if self.source_file.document_id != self.document.id:
            raise ValueError("Source file belongs to a different document.")
        if self.source_file.content_type != "application/pdf":
            raise ValueError("Nur PDF-Dokumente können aufgeteilt werden.")
        if len(self.parts) < 2:
            raise ValueError("Mindestens zwei Teildokumente sind erforderlich.")

        page_count = pdf_page_count(self.source_file)
        if page_count < 2:
            raise ValueError("Das Dokument enthält nicht genug Seiten.")
        self._validate_parts(page_count)

        created_documents = []
        for index, part in enumerate(self.parts, start=1):
            extracted_pdf = _extract_pdf_pages(
                source_file=self.source_file,
                start_page=part.start_page,
                end_page=part.end_page,
            )
            filename = self._part_filename(index=index, part=part)
            document, _document_file = CreateDocumentFromUpload(
                tenant=self.document.tenant,
                title=part.title.strip(),
                space=part.target_space,
                file_obj=io.BytesIO(extracted_pdf),
                original_filename=filename,
                content_type="application/pdf",
                created_by=self.actor,
                document_date=self.document.document_date,
            ).execute()
            created_documents.append(document)
            RecordAuditEvent(
                tenant=self.document.tenant,
                actor=self.actor,
                event_type="document.split_part_created",
                object_type="documents.Document",
                object_id=str(document.id),
                data={
                    "source_document_id": self.document.id,
                    "source_file_id": self.source_file.id,
                    "part_index": index,
                    "start_page": part.start_page,
                    "end_page": part.end_page,
                    "target_space_id": part.target_space.id,
                    "target_space_path": part.target_space.path,
                },
            ).execute()

        RecordAuditEvent(
            tenant=self.document.tenant,
            actor=self.actor,
            event_type="document.split",
            object_type="documents.Document",
            object_id=str(self.document.id),
            data={
                "source_file_id": self.source_file.id,
                "parts": [
                    {
                        "document_id": created_document.id,
                        "start_page": part.start_page,
                        "end_page": part.end_page,
                        "target_space_id": part.target_space.id,
                    }
                    for created_document, part in zip(
                        created_documents,
                        self.parts,
                        strict=True,
                    )
                ],
                "keep_original": self.keep_original,
            },
        ).execute()

        if not self.keep_original:
            DeleteDocument(
                document=self.document,
                reason="Aufgeteilt",
                actor=self.actor,
            ).execute()

        return created_documents

    def _validate_parts(self, page_count: int) -> None:
        expected_start = 1
        for part in self.parts:
            if part.target_space.tenant_id != self.document.tenant_id:
                raise ValueError("Zielbox gehört zu einem anderen Tenant.")
            if part.start_page != expected_start:
                raise ValueError("Die Seitenbereiche müssen lückenlos sein.")
            if part.end_page < part.start_page:
                raise ValueError("Ungültiger Seitenbereich.")
            expected_start = part.end_page + 1
        if expected_start != page_count + 1:
            raise ValueError("Die Seitenbereiche müssen alle Seiten abdecken.")

    def _part_filename(self, *, index: int, part: DocumentSplitPart) -> str:
        path = Path(self.source_file.original_filename)
        stem = path.stem or f"dokument-{self.document.id}"
        return f"{stem}-teil-{index}-seiten-{part.start_page}-{part.end_page}.pdf"


@dataclass(frozen=True)
class MergeDocuments:
    source_documents: list[Document]
    source_files: dict[int, DocumentFile]
    page_order: list[tuple[int, int]]
    target_space: DocumentSpace
    title: str = ""
    delete_sources: bool = False
    actor: get_user_model() | None = None

    @transaction.atomic
    def execute(self) -> Document:
        if len(self.source_documents) < 2:
            raise ValueError("Mindestens zwei Dokumente sind erforderlich.")
        tenant = self.source_documents[0].tenant
        if self.target_space.tenant_id != tenant.id:
            raise ValueError("Zielbox gehört zu einem anderen Tenant.")
        document_ids = {document.id for document in self.source_documents}
        if any(document.tenant_id != tenant.id for document in self.source_documents):
            raise ValueError("Quelldokumente gehören zu unterschiedlichen Tenants.")
        if set(self.source_files) != document_ids:
            raise ValueError("Für mindestens ein Dokument fehlt die Quelldatei.")

        merged_pdf = self._merge_pages()
        primary_document = self.source_documents[0]
        filename = (
            f"{Path(primary_document.title).stem or 'dokument'}"
            "-zusammengefuehrt.pdf"
        )
        merged_document, _merged_file = CreateDocumentFromUpload(
            tenant=tenant,
            title=self.title.strip(),
            space=self.target_space,
            file_obj=io.BytesIO(merged_pdf),
            original_filename=filename,
            content_type="application/pdf",
            created_by=self.actor,
            document_date=primary_document.document_date,
        ).execute()

        RecordAuditEvent(
            tenant=tenant,
            actor=self.actor,
            event_type="document.merge",
            object_type="documents.Document",
            object_id=str(merged_document.id),
            data={
                "source_document_ids": [
                    document.id for document in self.source_documents
                ],
                "target_space_id": self.target_space.id,
                "page_count": len(self.page_order),
                "delete_sources": self.delete_sources,
            },
        ).execute()

        if self.delete_sources:
            for document in self.source_documents:
                DeleteDocument(
                    document=document,
                    reason="Zusammengeführt",
                    actor=self.actor,
                ).execute()
        return merged_document

    def _merge_pages(self) -> bytes:
        try:
            import pypdfium2 as pdfium
        except ImportError as exc:
            raise ValueError("PDF-Zusammenführung ist nicht verfügbar.") from exc

        source_pdfs = {}
        target_pdf = pdfium.PdfDocument.new()
        try:
            for document_id, source_file in self.source_files.items():
                if source_file.document_id != document_id:
                    raise ValueError("PDF-Datei gehört zum falschen Dokument.")
                if source_file.content_type == "application/pdf":
                    with default_storage.open(
                        source_file.storage_key, "rb"
                    ) as stored_file:
                        source_bytes = stored_file.read()
                elif source_file.content_type in MERGE_IMAGE_CONTENT_TYPES:
                    source_bytes = _merge_image_as_pdf(source_file)
                else:
                    raise ValueError(
                        "Es können nur PDF- und Bilddokumente zusammengeführt werden."
                    )
                source_pdfs[document_id] = pdfium.PdfDocument(source_bytes)

            for document_id, page_number in self.page_order:
                source_pdf = source_pdfs.get(document_id)
                if (
                    source_pdf is None
                    or page_number < 1
                    or page_number > len(source_pdf)
                ):
                    raise ValueError("Ungültige Seite in der Zusammenführung.")
                target_pdf.import_pages(source_pdf, pages=[page_number - 1])
            output = io.BytesIO()
            target_pdf.save(output)
            return output.getvalue()
        finally:
            target_pdf.close()
            for source_pdf in source_pdfs.values():
                source_pdf.close()


def _merge_image_as_pdf(source_file: DocumentFile) -> bytes:
    try:
        from PIL import Image, ImageOps
    except ImportError as exc:
        raise ValueError("Bildkonvertierung ist nicht verfügbar.") from exc

    try:
        with (
            default_storage.open(source_file.storage_key, "rb") as stored_file,
            Image.open(stored_file) as image,
        ):
            page = ImageOps.exif_transpose(image)
            page.load()
            if page.mode in {"RGBA", "LA"} or (
                page.mode == "P" and "transparency" in page.info
            ):
                page_with_alpha = page.convert("RGBA")
                background = Image.new("RGB", page.size, "white")
                background.paste(page_with_alpha, mask=page_with_alpha.getchannel("A"))
                page = background
            elif page.mode != "RGB":
                page = page.convert("RGB")
            output = io.BytesIO()
            page.save(output, format="PDF", resolution=300, quality=95)
            return output.getvalue()
    except Exception as exc:
        raise ValueError(
            "Das Bild konnte nicht in eine PDF-Seite umgewandelt werden."
        ) from exc


@dataclass(frozen=True)
class UpdateDocumentCoreMetadata:
    document: Document
    title: str
    document_date: date | None
    space: DocumentSpace
    actor: get_user_model() | None = None

    @transaction.atomic
    def execute(self) -> Document:
        title = self.title.strip()
        if not title:
            raise ValueError("Document title cannot be empty.")
        if self.space.tenant_id != self.document.tenant_id:
            raise ValueError("Document space belongs to a different tenant.")

        previous_title = self.document.title
        previous_title_source = self.document.title_source
        previous_document_date = self.document.document_date
        previous_space = self.document.space
        space_changed = self.space.id != previous_space.id
        self.document.title = title
        if title != previous_title:
            self.document.title_source = Document.TitleSource.MANUAL
        self.document.document_date = self.document_date
        self.document.space = self.space
        self.document.save(
            update_fields=[
                "title",
                "title_source",
                "document_date",
                "space",
                "updated_at",
            ]
        )
        if space_changed:
            from doksio.workflows.services import (
                CancelRunningWorkflowsForDocument,
                StartMatchingWorkflowsForDocument,
            )

            CancelRunningWorkflowsForDocument(
                document=self.document,
                actor=self.actor,
                reason="document_moved",
            ).execute()
            transaction.on_commit(
                lambda: StartMatchingWorkflowsForDocument(
                    document=self.document,
                    actor=self.actor,
                ).execute()
            )

        RecordAuditEvent(
            tenant=self.document.tenant,
            actor=self.actor,
            event_type="document_core_metadata.updated",
            object_type="documents.Document",
            object_id=str(self.document.id),
            data={
                "document_id": self.document.id,
                "title": self.document.title,
                "previous_title": previous_title,
                "title_source": self.document.title_source,
                "previous_title_source": previous_title_source,
                "space_id": self.document.space_id,
                "space_path": self.document.space.path,
                "previous_space_id": previous_space.id,
                "previous_space_path": previous_space.path,
                "space_changed": space_changed,
                "document_date": (
                    self.document.document_date.isoformat()
                    if self.document.document_date
                    else None
                ),
                "previous_document_date": (
                    previous_document_date.isoformat()
                    if previous_document_date
                    else None
                ),
            },
        ).execute()
        _schedule_search_index_rebuild(self.document)
        return self.document


@dataclass(frozen=True)
class DeleteDocument:
    document: Document
    reason: str
    actor: get_user_model() | None = None

    @transaction.atomic
    def execute(self) -> Document:
        reason = self.reason.strip()
        if not reason:
            raise ValueError("Delete reason cannot be empty.")
        if self.document.status == Document.Status.DELETED:
            return self.document

        from doksio.workflows.services import CancelRunningWorkflowsForDocument

        previous_status = self.document.status
        self.document.status = Document.Status.DELETED
        self.document.deleted_reason = reason
        self.document.deleted_at = timezone.now()
        self.document.deleted_by = self.actor
        self.document.save(
            update_fields=[
                "status",
                "deleted_reason",
                "deleted_at",
                "deleted_by",
                "updated_at",
            ]
        )
        cancelled_instances = CancelRunningWorkflowsForDocument(
            document=self.document,
            actor=self.actor,
            reason="document_deleted",
        ).execute()
        RecordAuditEvent(
            tenant=self.document.tenant,
            actor=self.actor,
            event_type="document.deleted",
            object_type="documents.Document",
            object_id=str(self.document.id),
            data={
                "document_id": self.document.id,
                "title": self.document.title,
                "previous_status": previous_status,
                "status": self.document.status,
                "space_id": self.document.space_id,
                "space_path": self.document.space.path,
                "reason": reason,
                "cancelled_workflow_instance_ids": [
                    instance.id for instance in cancelled_instances
                ],
            },
        ).execute()
        return self.document


@dataclass(frozen=True)
class DeleteDocumentSpace:
    class Strategy:
        MOVE = "move"
        DELETE_DOCUMENTS = "delete_documents"

    document_space: DocumentSpace
    strategy: str
    target_space: DocumentSpace | None = None
    delete_reason: str = ""
    actor: get_user_model() | None = None

    @transaction.atomic
    def execute(self) -> list[DocumentSpace]:
        subtree_filter = Q(path=self.document_space.path) | Q(
            path__startswith=f"{self.document_space.path.rstrip('/')}/"
        )
        subtree_spaces = list(
            DocumentSpace.objects.select_for_update()
            .filter(
                tenant=self.document_space.tenant,
                deleted_at__isnull=True,
            )
            .filter(subtree_filter)
            .order_by("-path")
        )
        subtree_ids = [space.id for space in subtree_spaces]
        if not subtree_ids:
            return []

        documents = list(
            Document.objects.select_for_update()
            .filter(tenant=self.document_space.tenant, space_id__in=subtree_ids)
            .select_related("space")
            .order_by("id")
        )

        if self.strategy == self.Strategy.MOVE:
            if self.target_space is None:
                raise ValueError("Target document space is required.")
            if self.target_space.tenant_id != self.document_space.tenant_id:
                raise ValueError("Target document space belongs to a different tenant.")
            if self.target_space.id in subtree_ids:
                raise ValueError("Target document space cannot be deleted.")
            self._move_documents(documents)
        elif self.strategy == self.Strategy.DELETE_DOCUMENTS:
            if not self.delete_reason.strip():
                raise ValueError("Delete reason is required.")
            self._delete_documents(documents)
        else:
            raise ValueError("Unknown document space delete strategy.")

        deleted_at = timezone.now()
        for space in subtree_spaces:
            space.is_active = False
            space.deleted_at = deleted_at
            space.deleted_by = self.actor
            space.deleted_strategy = self.strategy
            space.save(
                update_fields=[
                    "is_active",
                    "deleted_at",
                    "deleted_by",
                    "deleted_strategy",
                    "updated_at",
                ]
            )

        RecordAuditEvent(
            tenant=self.document_space.tenant,
            actor=self.actor,
            event_type="document_space.deleted",
            object_type="documents.DocumentSpace",
            object_id=str(self.document_space.id),
            data={
                "document_space_id": self.document_space.id,
                "document_space_path": self.document_space.path,
                "deleted_space_ids": subtree_ids,
                "strategy": self.strategy,
                "target_space_id": self.target_space.id if self.target_space else None,
                "target_space_path": (
                    self.target_space.path if self.target_space else ""
                ),
                "document_count": len(documents),
            },
        ).execute()
        return subtree_spaces

    def _move_documents(self, documents: list[Document]) -> None:
        assert self.target_space is not None
        for document in documents:
            if document.status == Document.Status.DELETED:
                previous_space = document.space
                document.space = self.target_space
                document.save(update_fields=["space", "updated_at"])
                RecordAuditEvent(
                    tenant=document.tenant,
                    actor=self.actor,
                    event_type="document_core_metadata.updated",
                    object_type="documents.Document",
                    object_id=str(document.id),
                    data={
                        "document_id": document.id,
                        "title": document.title,
                        "previous_title": document.title,
                        "title_source": document.title_source,
                        "previous_title_source": document.title_source,
                        "space_id": document.space_id,
                        "space_path": document.space.path,
                        "previous_space_id": previous_space.id,
                        "previous_space_path": previous_space.path,
                        "space_changed": True,
                        "document_date": (
                            document.document_date.isoformat()
                            if document.document_date
                            else None
                        ),
                        "previous_document_date": (
                            document.document_date.isoformat()
                            if document.document_date
                            else None
                        ),
                    },
                ).execute()
                _schedule_search_index_rebuild(document)
                continue

            UpdateDocumentCoreMetadata(
                document=document,
                title=document.title,
                document_date=document.document_date,
                space=self.target_space,
                actor=self.actor,
            ).execute()

    def _delete_documents(self, documents: list[Document]) -> None:
        for document in documents:
            DeleteDocument(
                document=document,
                reason=self.delete_reason,
                actor=self.actor,
            ).execute()


@dataclass(frozen=True)
class EmptyDocumentSpace:
    document_space: DocumentSpace
    actor: get_user_model() | None = None

    @transaction.atomic
    def execute(self) -> int:
        DocumentSpace.objects.select_for_update().get(
            id=self.document_space.id,
            tenant=self.document_space.tenant,
            deleted_at__isnull=True,
        )
        documents = Document.objects.select_for_update().filter(
            tenant=self.document_space.tenant,
            space=self.document_space,
        )
        document_ids = list(documents.values_list("id", flat=True))
        if not document_ids:
            RecordAuditEvent(
                tenant=self.document_space.tenant,
                actor=self.actor,
                event_type="document_space.emptied",
                object_type="documents.DocumentSpace",
                object_id=str(self.document_space.id),
                data={
                    "document_space_id": self.document_space.id,
                    "document_space_path": self.document_space.path,
                    "document_count": 0,
                    "hard_delete": True,
                },
            ).execute()
            return 0

        files = DocumentFile.objects.filter(document_id__in=document_ids)
        file_ids = list(files.values_list("id", flat=True))
        storage_keys = list(files.values_list("storage_key", flat=True))

        from doksio.exports.models import ExportRunItem

        ExportRunItem.objects.filter(
            Q(document_id__in=document_ids) | Q(document_file_id__in=file_ids),
        ).delete()

        DocumentFile.objects.filter(
            id__in=file_ids,
            derivative_of__isnull=False,
        ).delete()
        DocumentFile.objects.filter(id__in=file_ids).delete()
        deleted_count, _deleted_by_model = documents.delete()

        RecordAuditEvent(
            tenant=self.document_space.tenant,
            actor=self.actor,
            event_type="document_space.emptied",
            object_type="documents.DocumentSpace",
            object_id=str(self.document_space.id),
            data={
                "document_space_id": self.document_space.id,
                "document_space_path": self.document_space.path,
                "document_ids": document_ids,
                "document_count": len(document_ids),
                "storage_key_count": len(storage_keys),
                "hard_delete": True,
                "deleted_model_count": deleted_count,
            },
        ).execute()
        transaction.on_commit(lambda: _delete_storage_keys(storage_keys))
        return len(document_ids)


def _delete_storage_keys(storage_keys: list[str]) -> None:
    for storage_key in storage_keys:
        if storage_key:
            default_storage.delete(storage_key)


@dataclass(frozen=True)
class AddDocumentComment:
    document: Document
    body: str
    actor: get_user_model() | None = None

    @transaction.atomic
    def execute(self) -> DocumentComment:
        body = self.body.strip()
        if not body:
            raise ValueError("Document comment body cannot be empty.")

        previously_mentioned_users = list(
            get_user_model()
            .objects.filter(
                mentioned_document_comments__document=self.document,
                tenant_memberships__tenant=self.document.tenant,
                tenant_memberships__is_active=True,
                is_active=True,
            )
            .exclude(id=getattr(self.actor, "id", None))
            .select_related("doksio_profile")
            .distinct()
        )
        comment = DocumentComment.objects.create(
            tenant=self.document.tenant,
            document=self.document,
            body=body,
            created_by=self.actor,
        )
        directly_mentioned_users, mentioned_roles = mentioned_entities_from_text(
            body,
            self.document.tenant,
        )
        role_users = list(
            get_user_model()
            .objects.filter(
                tenant_memberships__tenant=self.document.tenant,
                tenant_memberships__is_active=True,
                tenant_memberships__roles__in=mentioned_roles,
                is_active=True,
            )
            .select_related("doksio_profile")
            .distinct()
        )
        from doksio.documents.policies import can_view_document

        mentioned_users = [
            user
            for user in {
                user.id: user
                for user in [*directly_mentioned_users, *role_users]
            }.values()
            if user != self.actor and can_view_document(user, self.document)
        ]
        if mentioned_users:
            comment.mentioned_users.set(mentioned_users)
        if mentioned_roles:
            comment.mentioned_roles.set(mentioned_roles)
        notification_users = {
            user.id: user for user in [*previously_mentioned_users, *mentioned_users]
        }
        if notification_users:
            self._notify_comment_users(
                comment,
                list(notification_users.values()),
                directly_mentioned_user_ids={user.id for user in mentioned_users},
            )

        RecordAuditEvent(
            tenant=self.document.tenant,
            actor=self.actor,
            event_type="document_comment.created",
            object_type="documents.DocumentComment",
            object_id=str(comment.id),
            data={
                "document_id": self.document.id,
                "body_length": len(body),
                "mentioned_user_ids": [user.id for user in mentioned_users],
                "mentioned_role_ids": [role.id for role in mentioned_roles],
            },
        ).execute()
        _schedule_search_index_rebuild(self.document)
        return comment

    def _notify_comment_users(
        self,
        comment: DocumentComment,
        users: list,
        *,
        directly_mentioned_user_ids: set[int],
    ) -> None:
        from doksio.accounts.models import Notification
        from doksio.accounts.services import CreateNotification

        actor_name = display_name_for_user(self.actor) if self.actor else "Jemand"
        link_url = reverse(
            "documents:detail",
            kwargs={
                "tenant_slug": self.document.tenant.slug,
                "document_id": self.document.id,
            },
        )
        for user in users:
            directly_mentioned = user.id in directly_mentioned_user_ids
            CreateNotification(
                tenant=self.document.tenant,
                recipient=user,
                notification_type=Notification.Type.DOCUMENT_COMMENT_MENTION,
                title=(
                    "Du wurdest erwähnt" if directly_mentioned else "Neuer Kommentar"
                ),
                body=(
                    (
                        f"{actor_name} hat dich in einem Kommentar erwähnt."
                        if directly_mentioned
                        else (
                            f"{actor_name} hat ein Dokument kommentiert, "
                            "in dem du zuvor erwähnt wurdest."
                        )
                    )
                    + "\n\n"
                    f"Dokument: {self.document.title}"
                ),
                link_url=link_url,
                document=self.document,
                document_comment=comment,
            ).execute()


@dataclass(frozen=True)
class AddDocumentReviewMarker:
    document: Document
    symbol: str
    page_number: int
    x: float
    y: float
    size: float
    actor: get_user_model() | None = None

    @transaction.atomic
    def execute(self) -> DocumentReviewMarker:
        if not self.document.space.advanced_review_assist_enabled:
            raise ValueError("Advanced review assist is not enabled.")
        if self.symbol not in DocumentReviewMarker.Symbol.values:
            raise ValueError("Unknown review marker symbol.")
        if self.page_number < 1:
            raise ValueError("Review marker page number must be positive.")
        if not 0 <= self.x <= 1 or not 0 <= self.y <= 1:
            raise ValueError("Review marker coordinates must be normalized.")
        if not 0.015 <= self.size <= 0.15:
            raise ValueError("Review marker size is out of range.")

        marker = DocumentReviewMarker.objects.create(
            tenant=self.document.tenant,
            document=self.document,
            symbol=self.symbol,
            page_number=self.page_number,
            x=self.x,
            y=self.y,
            size=self.size,
            created_by=self.actor,
        )
        return marker


@dataclass(frozen=True)
class RemoveDocumentReviewMarker:
    marker: DocumentReviewMarker

    @transaction.atomic
    def execute(self) -> None:
        self.marker.delete()


def _normalize_tag_name(name: str) -> tuple[str, str]:
    normalized_name = " ".join(name.strip().split())
    slug = slugify(normalized_name)
    if not normalized_name or not slug:
        raise ValueError("Document tag name cannot be empty.")
    return normalized_name, slug


@dataclass(frozen=True)
class SetDocumentTags:
    document: Document
    tag_names: list[str]
    actor: get_user_model() | None = None

    @transaction.atomic
    def execute(self) -> list[DocumentTagAssignment]:
        tags: list[DocumentTag] = []
        seen_slugs: set[str] = set()
        for raw_name in self.tag_names:
            name, slug = _normalize_tag_name(raw_name)
            if slug in seen_slugs:
                continue
            seen_slugs.add(slug)
            tag, _created = DocumentTag.objects.get_or_create(
                tenant=self.document.tenant,
                slug=slug,
                defaults={"name": name},
            )
            tags.append(tag)

        current_assignments = DocumentTagAssignment.objects.filter(
            document=self.document,
        ).select_related("tag")
        current_by_slug = {
            assignment.tag.slug: assignment for assignment in current_assignments
        }

        desired_slugs = {tag.slug for tag in tags}
        for slug, assignment in current_by_slug.items():
            if slug not in desired_slugs:
                assignment.delete()

        assignments: list[DocumentTagAssignment] = []
        for tag in tags:
            assignment, _created = DocumentTagAssignment.objects.get_or_create(
                tenant=self.document.tenant,
                document=self.document,
                tag=tag,
                defaults={"created_by": self.actor},
            )
            assignments.append(assignment)

        RecordAuditEvent(
            tenant=self.document.tenant,
            actor=self.actor,
            event_type="document_tags.updated",
            object_type="documents.Document",
            object_id=str(self.document.id),
            data={
                "document_id": self.document.id,
                "tags": [tag.name for tag in tags],
            },
        ).execute()
        _schedule_search_index_rebuild(self.document)
        return assignments


@dataclass(frozen=True)
class UpdateDocumentMetadata:
    document: Document
    metadata: dict
    actor: get_user_model() | None = None

    @transaction.atomic
    def execute(self) -> Document:
        previous_metadata = self.document.metadata.copy()
        self.document.metadata = self.metadata
        self.document.save(update_fields=["metadata", "updated_at"])
        RecordAuditEvent(
            tenant=self.document.tenant,
            actor=self.actor,
            event_type="document_metadata.updated",
            object_type="documents.Document",
            object_id=str(self.document.id),
            data={
                "document_id": self.document.id,
                "metadata": self.document.metadata,
                "previous_metadata": previous_metadata,
            },
        ).execute()
        _schedule_search_index_rebuild(self.document)
        ReconcileAutomaticMetadataRelations(
            document=self.document,
            actor=self.actor,
        ).execute()
        return self.document


def metadata_value_from_ocr_regex(
    pattern: str,
    replacement: str,
    ocr_text: str,
) -> str:
    if not pattern or not ocr_text:
        return ""
    match = re.search(pattern, ocr_text, flags=re.MULTILINE)
    if match is None:
        return ""
    if replacement:
        value = match.expand(replacement)
    elif match.groups():
        value = match.group(1)
    else:
        value = match.group(0)
    return value.strip()


@dataclass(frozen=True)
class ApplyOcrMetadataRules:
    document: Document
    ocr_text: str
    actor: get_user_model() | None = None

    def execute(self) -> Document:
        metadata = dict(self.document.metadata or {})
        changed = False
        for field in effective_metadata_fields(self.document.space):
            if field.field_type not in {
                DocumentMetadataField.FieldType.TEXT,
                DocumentMetadataField.FieldType.MULTILINE_TEXT,
            }:
                continue
            if metadata.get(field.slug) not in (None, ""):
                continue
            value = metadata_value_from_ocr_regex(
                field.regex_pattern,
                field.regex_replacement,
                self.ocr_text,
            )
            if not value:
                continue
            metadata[field.slug] = value
            changed = True
        if not changed:
            return self.document
        return UpdateDocumentMetadata(
            document=self.document,
            metadata=metadata,
            actor=self.actor,
        ).execute()


@dataclass(frozen=True)
class ReconcileAutomaticMetadataRelations:
    document: Document
    actor: get_user_model() | None = None

    def execute(self) -> int:
        changed_relations = 0
        effective_fields = effective_metadata_fields(self.document.space)
        enabled_fields = [
            field for field in effective_fields if field.auto_link_matching_values
        ]
        enabled_field_ids = {field.id for field in enabled_fields}
        stale_for_disabled_fields = DocumentRelation.objects.filter(
            Q(first_document=self.document) | Q(second_document=self.document),
            automatic_metadata_field__isnull=False,
        ).exclude(automatic_metadata_field_id__in=enabled_field_ids)
        for relation in list(stale_for_disabled_fields):
            RemoveDocumentRelation(relation=relation, actor=self.actor).execute()
            changed_relations += 1

        for field in enabled_fields:
            value = (self.document.metadata or {}).get(field.slug)
            matching_documents = Document.objects.none()
            if value not in (None, "", []):
                matching_documents = Document.objects.filter(
                    tenant=self.document.tenant,
                    status=Document.Status.ACTIVE,
                    **{f"metadata__{field.slug}": value},
                ).exclude(id=self.document.id)
                if field.propagate_to_child_spaces:
                    matching_documents = matching_documents.filter(
                        Q(space=field.space)
                        | Q(
                            space__path__startswith=(
                                f"{field.space.path.rstrip('/')}/"
                            )
                        )
                    )
                else:
                    matching_documents = matching_documents.filter(space=field.space)

            matching_ids = set(
                matching_documents.values_list("id", flat=True)
            )
            stale_relations = DocumentRelation.objects.filter(
                Q(first_document=self.document) | Q(second_document=self.document),
                automatic_metadata_field=field,
            ).exclude(
                Q(first_document_id__in=matching_ids)
                | Q(second_document_id__in=matching_ids)
            )
            for relation in list(stale_relations):
                RemoveDocumentRelation(relation=relation, actor=self.actor).execute()
                changed_relations += 1

            for matching_document in matching_documents:
                first_document, second_document = _ordered_relation_documents(
                    self.document,
                    matching_document,
                )
                relation_exists = DocumentRelation.objects.filter(
                    first_document=first_document,
                    second_document=second_document,
                ).exists()
                AddDocumentRelation(
                    document=self.document,
                    related_document=matching_document,
                    actor=self.actor,
                    automatic_metadata_field=field,
                ).execute()
                if not relation_exists:
                    changed_relations += 1
        return changed_relations
