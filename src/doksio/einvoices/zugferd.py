from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
from io import BytesIO
from typing import BinaryIO
from xml.etree import ElementTree

ZUGFERD_FILENAMES = {
    "factur-x.xml",
    "zugferd-invoice.xml",
    "zugferd.xml",
    "xrechnung.xml",
}
XML_INVOICE_CONTENT_TYPES = {"application/xml", "text/xml"}


@dataclass(frozen=True)
class ExtractedEInvoice:
    source_filename: str
    raw_xml: str
    data: dict
    xml_bytes: bytes = b""


def extract_einvoice_from_file(
    file_obj: BinaryIO, content_type: str, filename: str
) -> ExtractedEInvoice | None:
    if content_type == "application/pdf":
        return extract_einvoice_from_pdf(file_obj)
    if content_type not in XML_INVOICE_CONTENT_TYPES:
        return None

    content = file_obj.read()
    data = parse_invoice_xml(content)
    if not data.get("invoice_number"):
        return None
    return ExtractedEInvoice(
        source_filename=filename,
        raw_xml=_decode_xml(content),
        xml_bytes=content,
        data={"source": "xml", "source_filename": filename, **data},
    )


def extract_einvoice_from_pdf(file_obj: BinaryIO) -> ExtractedEInvoice | None:
    content = file_obj.read()
    if not content:
        return None

    attachment = (
        _extract_with_facturx(content)
        or _extract_with_pypdf(content)
        or _extract_plain_xml(content)
    )
    if attachment is None:
        return None

    source_filename, xml_bytes = attachment
    raw_xml = _decode_xml(xml_bytes)
    if not raw_xml:
        return None

    parsed_data = parse_invoice_xml(raw_xml)
    if not parsed_data:
        return None

    return ExtractedEInvoice(
        source_filename=source_filename,
        raw_xml=raw_xml,
        xml_bytes=xml_bytes,
        data={
            "source": "zugferd",
            "source_filename": source_filename,
            **parsed_data,
        },
    )


def _extract_with_facturx(content: bytes) -> tuple[str, bytes] | None:
    try:
        import facturx
    except ImportError:
        return None

    pdf_file = BytesIO(content)
    extract = getattr(facturx, "get_xml_from_pdf", None)
    if extract is None:
        return None

    for kwargs in (
        {"check_xsd": False},
        {"check_xsd": False, "check_schematron": False},
        {},
    ):
        pdf_file.seek(0)
        try:
            xml_content = extract(pdf_file, **kwargs)
        except (TypeError, ValueError):
            continue
        except Exception:
            return None
        attachment = _attachment_from_facturx_value(xml_content)
        if attachment:
            return attachment
    return None


def _attachment_from_facturx_value(value) -> tuple[str, bytes] | None:
    if isinstance(value, tuple) and len(value) == 2:
        filename, xml_content = value
        xml_bytes = _first_attachment_value(xml_content)
        if isinstance(filename, str) and xml_bytes:
            return filename, xml_bytes

    xml_bytes = _first_attachment_value(value)
    if xml_bytes:
        return "factur-x.xml", xml_bytes
    return None


class _InvoiceTreeBuilder(ElementTree.TreeBuilder):
    def doctype(self, name, pubid, system):
        raise ElementTree.ParseError("Invoice XML must not contain a DTD")


def parse_invoice_xml(raw_xml: str | bytes) -> dict:
    try:
        root = ElementTree.fromstring(
            raw_xml, parser=ElementTree.XMLParser(target=_InvoiceTreeBuilder())
        )
    except (ElementTree.ParseError, LookupError, ValueError):
        return {}

    root_name = _local_name(root.tag)
    if root_name == "CrossIndustryInvoice":
        data = _parse_cross_industry_invoice(root)
    elif root_name in ("Invoice", "CreditNote"):
        data = _parse_ubl_invoice(root)
    else:
        return {}
    cii = root_name == "CrossIndustryInvoice"
    data.update(_viewer_details(root, cii=cii))
    refs = dict.fromkeys(data["delivery_references"])
    if cii:
        for number in _delivery_references(
            root, "DeliveryNoteReferencedDocument", "IssuerAssignedID"
        ):
            refs[number] = None
    for line in data["lines"]:
        if delivery := line.get("delivery"):
            refs[delivery["number"]] = None
    data["delivery_references"] = list(refs)
    return data


def _extract_with_pypdf(content: bytes) -> tuple[str, bytes] | None:
    try:
        from pypdf import PdfReader
    except ImportError:
        return None

    try:
        reader = PdfReader(BytesIO(content))
    except Exception:
        return None

    try:
        attachments = getattr(reader, "attachments", {}) or {}
    except Exception:
        return None

    for filename, values in attachments.items():
        normalized_filename = filename.lower()
        if not (
            normalized_filename.endswith(".xml")
            or normalized_filename in ZUGFERD_FILENAMES
        ):
            continue
        xml_bytes = _first_attachment_value(values)
        if xml_bytes:
            return filename, xml_bytes
    return None


def _first_attachment_value(value) -> bytes | None:
    if isinstance(value, bytes):
        return value
    if isinstance(value, str):
        return value.encode()
    if isinstance(value, list | tuple):
        for item in value:
            extracted = _first_attachment_value(item)
            if extracted:
                return extracted
    return None


def _extract_plain_xml(content: bytes) -> tuple[str, bytes] | None:
    start = content.find(b"<?xml")
    if start < 0:
        return None

    candidates = [
        b"</rsm:CrossIndustryInvoice>",
        b"</CrossIndustryInvoice>",
        b"</Invoice>",
        b"</CreditNote>",
    ]
    end_positions = []
    for candidate in candidates:
        position = content.find(candidate, start)
        if position >= 0:
            end_positions.append(position + len(candidate))
    if not end_positions:
        return None

    end = min(end_positions)
    return "embedded-invoice.xml", content[start:end]


def _decode_xml(xml_bytes: bytes) -> str:
    for encoding in ("utf-8-sig", "utf-8", "iso-8859-1"):
        try:
            return xml_bytes.decode(encoding).strip()
        except UnicodeDecodeError:
            continue
    return ""


def _delivery_references(
    root: ElementTree.Element, element: str, key: str
) -> list[str]:
    references = (
        _text(reference, key) for reference in _iter_descendants(root, element)
    )
    return list(dict.fromkeys(value for value in references if value))


def _address(root: ElementTree.Element, party: str, *, cii: bool) -> str:
    node = _find_descendant(root, party)
    if node is None:
        return ""
    address = _find_descendant(node, "PostalTradeAddress" if cii else "PostalAddress")
    if not cii and address is None:
        address = _find_child(node, "Address")
    if address is None:
        return ""
    if cii:
        street = _text(address, "LineOne")
        extra = _text(address, "LineTwo")
        city = [_text(address, "PostcodeCode"), _text(address, "CityName")]
        country = _text(address, "CountryID")
    else:
        street = _text(address, "StreetName")
        extra = _text(address, "AdditionalStreetName")
        city = [_text(address, "PostalZone"), _text(address, "CityName")]
        country = _text(address, "Country", "IdentificationCode")
    return "\n".join(filter(None, [street, extra, " ".join(city).strip(), country]))


def _adjustments(parent, *, cii):
    if parent is None:
        return
    for node in parent:
        if _local_name(node.tag) != (
            "SpecifiedTradeAllowanceCharge" if cii else "AllowanceCharge"
        ):
            continue
        flag = (
            _text(node, "ChargeIndicator", "Indicator")
            if cii
            else _text(node, "ChargeIndicator")
        ).lower()
        yield (
            {
                "charge": flag,
                "amount": _text(node, "ActualAmount" if cii else "Amount"),
                "percent": _text(
                    node, "CalculationPercent" if cii else "MultiplierFactorNumeric"
                ),
                "base": _text(node, "BasisAmount" if cii else "BaseAmount"),
                "reason": _text(node, "Reason" if cii else "AllowanceChargeReason"),
            },
            node,
        )


def _header_adjustments(root, *, cii, charges=False):
    parent = root
    if cii:
        for tag in ("SupplyChainTradeTransaction", "ApplicableHeaderTradeSettlement"):
            parent = _find_child(parent, tag)
            if parent is None:
                return []
    discounts = []
    for adjustment, node in _adjustments(parent, cii=cii):
        if adjustment["charge"] not in (("true", "1") if charges else ("false", "0")):
            continue
        tax = "CategoryTradeTax" if cii else "TaxCategory"
        discounts.append(
            {
                **adjustment,
                "tax": _text(node, tax, "RateApplicablePercent" if cii else "Percent"),
                "category": _text(node, tax, "CategoryCode" if cii else "ID"),
            }
        )
    return discounts


def _values(root, path):
    nodes = root.findall("./" + "/".join("{*}" + tag for tag in path.split("/")))
    return list(
        dict.fromkeys(n.text.strip() for n in nodes if n.text and n.text.strip())
    )


def _period(parent, cii):
    if cii:
        start = _text(
            parent, "BillingSpecifiedPeriod", "StartDateTime", "DateTimeString"
        )
        end = _text(parent, "BillingSpecifiedPeriod", "EndDateTime", "DateTimeString")
    else:
        start = _text(parent, "InvoicePeriod", "StartDate")
        end = _text(parent, "InvoicePeriod", "EndDate")
    return _compact({"start": start, "end": end})


def _viewer_details(root, *, cii):
    settlement = (
        root.find("./{*}SupplyChainTradeTransaction/{*}ApplicableHeaderTradeSettlement")
        if cii
        else root
    )
    if settlement is None:
        settlement = ElementTree.Element("empty")
    prefix = (
        "SupplyChainTradeTransaction/ApplicableHeaderTradeAgreement/" if cii else ""
    )
    delivery = root.find(
        "./{*}SupplyChainTradeTransaction/{*}ApplicableHeaderTradeDelivery"
        if cii
        else "./{*}Delivery"
    )
    shipping = {}
    if delivery is not None:
        if cii:
            shipping = {
                "date": _text(
                    delivery,
                    "ActualDeliverySupplyChainEvent",
                    "OccurrenceDateTime",
                    "DateTimeString",
                ),
                "name": _text(delivery, "ShipToTradeParty", "Name"),
                "address": _address(delivery, "ShipToTradeParty", cii=True),
            }
        else:
            shipping = {
                "date": _text(delivery, "ActualDeliveryDate"),
                "name": _text(delivery, "DeliveryParty", "PartyName", "Name"),
                "address": _address(delivery, "DeliveryLocation", cii=False),
            }
    terms = []
    for node in settlement.findall(
        "./{*}SpecifiedTradePaymentTerms" if cii else "./{*}PaymentTerms"
    ):
        term = _compact(
            {
                "description": _text(node, "Description" if cii else "Note"),
                "due": _text(node, "DueDateDateTime", "DateTimeString")
                if cii
                else _text(node, "PaymentDueDate"),
                "discount": _text(
                    node, "ApplicableTradePaymentDiscountTerms", "CalculationPercent"
                )
                if cii
                else _text(node, "SettlementDiscountPercent"),
                "discount_date": ""
                if cii
                else _text(node, "SettlementPeriod", "EndDate"),
                "discount_days": _text(
                    node, "ApplicableTradePaymentDiscountTerms", "BasisPeriodMeasure"
                )
                if node.find(
                    "./{*}ApplicableTradePaymentDiscountTerms/{*}BasisPeriodMeasure[@unitCode='DAY']"
                )
                is not None
                else "",
            }
        )
        if term:
            terms.append(term)
    if not cii and (due := _text(root, "DueDate")):
        terms.insert(0, {"due": due})
    return {
        "charges": _header_adjustments(root, cii=cii, charges=True),
        "charge_total": _text(
            settlement,
            "SpecifiedTradeSettlementHeaderMonetarySummation",
            "ChargeTotalAmount",
        )
        if cii
        else _text(root, "LegalMonetaryTotal", "ChargeTotalAmount"),
        "shipping": _compact(shipping),
        "period": _period(settlement, cii),
        "orders": _values(
            root,
            prefix + "BuyerOrderReferencedDocument/IssuerAssignedID"
            if cii
            else "OrderReference/ID",
        ),
        "sales_orders": _values(
            root,
            prefix + "SellerOrderReferencedDocument/IssuerAssignedID"
            if cii
            else "OrderReference/SalesOrderID",
        ),
        "original_numbers": _values(
            settlement,
            "InvoiceReferencedDocument/IssuerAssignedID"
            if cii
            else "BillingReference/InvoiceDocumentReference/ID",
        ),
        "payment_terms": terms,
        "payment_codes": _values(
            settlement,
            "SpecifiedTradeSettlementPaymentMeans/TypeCode"
            if cii
            else "PaymentMeans/PaymentMeansCode",
        ),
        "payment_references": _values(
            settlement, "PaymentReference" if cii else "PaymentMeans/PaymentID"
        ),
        "mandates": _values(
            settlement,
            "SpecifiedTradePaymentTerms/DirectDebitMandateID"
            if cii
            else "PaymentMeans/PaymentMandate/ID",
        ),
    }


def _line_details(line, *, cii):
    product = "SpecifiedTradeProduct" if cii else "Item"
    ids = line.findall(
        "./{*}SpecifiedTradeProduct/{*}GlobalID"
        if cii
        else "./{*}Item/{*}StandardItemIdentification/{*}ID"
    )
    settlement = _find_child(line, "SpecifiedLineTradeSettlement") if cii else line
    details = {
        "delivery_date": _text(
            line,
            "SpecifiedLineTradeDelivery",
            "ActualDeliverySupplyChainEvent",
            "OccurrenceDateTime",
            "DateTimeString",
        )
        if cii
        else _text(line, "Delivery", "ActualDeliveryDate"),
        "sales_order": _text(
            line,
            "SpecifiedLineTradeAgreement",
            "SellerOrderReferencedDocument",
            "IssuerAssignedID",
        )
        if cii
        else "",
        "gtin": next(
            (n.text.strip() for n in ids if n.get("schemeID") == "0160" and n.text), ""
        ),
        "buyer_article": _text(line, product, "BuyerAssignedID")
        if cii
        else _text(line, product, "BuyersItemIdentification", "ID"),
        "notes": _values(
            line,
            "AssociatedDocumentLineDocument/IncludedNote/Content" if cii else "Note",
        ),
        "period": _period(settlement, cii) if settlement is not None else {},
        "order": _text(
            line,
            "SpecifiedLineTradeAgreement",
            "BuyerOrderReferencedDocument",
            "IssuerAssignedID",
        )
        if cii
        else _text(line, "OrderLineReference", "OrderReference", "ID"),
    }
    if cii:
        price = line.find(
            "./{*}SpecifiedLineTradeAgreement/{*}GrossPriceProductTradePrice"
        )
        if price is not None:
            details["list_price"] = _text(price, "ChargeAmount")
            details["price_adjustments"] = [
                {
                    "charge": _text(node, "ChargeIndicator", "Indicator"),
                    "amount": _text(node, "ActualAmount"),
                    "reason": _text(node, "Reason"),
                }
                for node in price.findall("./{*}AppliedTradeAllowanceCharge")
            ]
    else:
        price = _find_child(line, "Price")
        details["price_adjustments"] = [
            adj for adj, _ in _adjustments(price, cii=False)
        ]
        if price is not None:
            details["list_price"] = _text(price, "AllowanceCharge", "BaseAmount")
    if not details.get("price_adjustments"):
        details.pop("list_price", None)
    return {key: value for key, value in details.items() if value}


def _line_delivery(line, *, cii):
    if not cii:
        for ref in _iter_descendants(line, "DespatchLineReference"):
            number = _text(ref, "DocumentReference", "ID")
            if number:
                return {
                    "number": number,
                    "position": _text(ref, "LineID"),
                    "date": _text(ref, "DocumentReference", "IssueDate"),
                }
        return None

    for tag in (
        "DeliveryNoteReferencedDocument",
        "DespatchAdviceReferencedDocument",
        "AdditionalReferencedDocument",
    ):
        for ref in _iter_descendants(line, tag):
            number = _text(ref, "IssuerAssignedID")
            position = _text(ref, "LineID")
            stamp = _text(ref, "FormattedIssueDateTime", "DateTimeString") or _text(
                ref, "IssueDateTime", "DateTimeString"
            )
            try:
                issued = date.fromisoformat(stamp).isoformat()
            except ValueError:
                issued = ""
            if not number:
                continue
            # Type 130 alone is a generic object reference, not a delivery note.
            if tag == "AdditionalReferencedDocument" and not (
                _text(ref, "TypeCode") == "130"
                and position
                and issued
                and ref
                in line.findall(
                    "./{*}SpecifiedLineTradeAgreement/{*}AdditionalReferencedDocument"
                )
            ):
                continue
            return {"number": number, "position": position, "date": issued}
    return None


def _invoice_lines(root: ElementTree.Element, *, cii: bool) -> list[dict]:
    lines = []
    credit = _local_name(root.tag) == "CreditNote"
    tag = (
        "IncludedSupplyChainTradeLineItem"
        if cii
        else ("CreditNoteLine" if credit else "InvoiceLine")
    )
    for line in _iter_descendants(root, tag):
        if cii:
            product = "SpecifiedTradeProduct"
            agreement = "SpecifiedLineTradeAgreement"
            settlement = "SpecifiedLineTradeSettlement"
            quantity = _find_descendant(line, "BilledQuantity")
            row = {
                "position": _text(line, "AssociatedDocumentLineDocument", "LineID"),
                "article": _text(line, product, "SellerAssignedID"),
                "category": _text(
                    line, settlement, "ApplicableTradeTax", "CategoryCode"
                ),
                "name": _text(line, product, "Name"),
                "description": _text(line, product, "Description"),
                "price": _text(
                    line, agreement, "NetPriceProductTradePrice", "ChargeAmount"
                ),
                "basis": _text(
                    line, agreement, "NetPriceProductTradePrice", "BasisQuantity"
                ),
                "tax": _text(
                    line, settlement, "ApplicableTradeTax", "RateApplicablePercent"
                ),
                "total": _text(
                    line,
                    settlement,
                    "SpecifiedTradeSettlementLineMonetarySummation",
                    "LineTotalAmount",
                ),
            }
        else:
            quantity = _find_child(
                line, "CreditedQuantity" if credit else "InvoicedQuantity"
            )
            row = {
                "position": _text(line, "ID"),
                "article": _text(line, "Item", "SellersItemIdentification", "ID"),
                "category": _text(line, "Item", "ClassifiedTaxCategory", "ID"),
                "name": _text(line, "Item", "Name"),
                "description": _text(line, "Item", "Description"),
                "price": _text(line, "Price", "PriceAmount"),
                "basis": _text(line, "Price", "BaseQuantity"),
                "tax": _text(line, "Item", "ClassifiedTaxCategory", "Percent"),
                "total": _text(line, "LineExtensionAmount"),
            }
        row.update(_line_details(line, cii=cii))
        if delivery := _line_delivery(line, cii=cii):
            row["delivery"] = delivery
        parent = _find_child(line, settlement) if cii else line
        adjustments = [item for item, _ in _adjustments(parent, cii=cii)]
        if adjustments:
            row["adjustments"] = adjustments
        if quantity is not None:
            row["quantity"] = (quantity.text or "").strip()
            row["unit"] = quantity.get("unitCode", "")
        lines.append(_compact(row))
    return lines


def _parse_cross_industry_invoice(root: ElementTree.Element) -> dict:
    data = {
        "syntax": "CII",
        "seller_address": _address(root, "SellerTradeParty", cii=True),
        "seller_tax_id": _text(
            root,
            "SupplyChainTradeTransaction",
            "ApplicableHeaderTradeAgreement",
            "SellerTradeParty",
            "SpecifiedTaxRegistration",
            "ID",
        ),
        "type_code": _text(root, "ExchangedDocument", "TypeCode"),
        "buyer_address": _address(root, "BuyerTradeParty", cii=True),
        "lines": _invoice_lines(root, cii=True),
        "discounts": _header_adjustments(root, cii=True),
        "delivery_references": _delivery_references(
            root, "DespatchAdviceReferencedDocument", "IssuerAssignedID"
        ),
        "profile": _text(
            root,
            "ExchangedDocumentContext",
            "GuidelineSpecifiedDocumentContextParameter",
            "ID",
        ),
        "invoice_number": _text(root, "ExchangedDocument", "ID"),
        "invoice_date": _text(
            root,
            "ExchangedDocument",
            "IssueDateTime",
            "DateTimeString",
        ),
        "seller_name": _text(
            root,
            "SupplyChainTradeTransaction",
            "ApplicableHeaderTradeAgreement",
            "SellerTradeParty",
            "Name",
        ),
        "buyer_name": _text(
            root,
            "SupplyChainTradeTransaction",
            "ApplicableHeaderTradeAgreement",
            "BuyerTradeParty",
            "Name",
        ),
        "currency": _text(
            root,
            "SupplyChainTradeTransaction",
            "ApplicableHeaderTradeSettlement",
            "InvoiceCurrencyCode",
        ),
        "line_total_amount": _text(
            root,
            "SupplyChainTradeTransaction",
            "ApplicableHeaderTradeSettlement",
            "SpecifiedTradeSettlementHeaderMonetarySummation",
            "LineTotalAmount",
        ),
        "tax_basis_total_amount": _text(
            root,
            "SupplyChainTradeTransaction",
            "ApplicableHeaderTradeSettlement",
            "SpecifiedTradeSettlementHeaderMonetarySummation",
            "TaxBasisTotalAmount",
        ),
        "tax_total_amount": _text(
            root,
            "SupplyChainTradeTransaction",
            "ApplicableHeaderTradeSettlement",
            "SpecifiedTradeSettlementHeaderMonetarySummation",
            "TaxTotalAmount",
        ),
        "grand_total_amount": _text(
            root,
            "SupplyChainTradeTransaction",
            "ApplicableHeaderTradeSettlement",
            "SpecifiedTradeSettlementHeaderMonetarySummation",
            "GrandTotalAmount",
        ),
        "due_payable_amount": _text(
            root,
            "SupplyChainTradeTransaction",
            "ApplicableHeaderTradeSettlement",
            "SpecifiedTradeSettlementHeaderMonetarySummation",
            "DuePayableAmount",
        ),
        "tax_breakdown": _parse_cii_tax_breakdown(root),
    }
    return _compact(data)


def _parse_ubl_invoice(root: ElementTree.Element) -> dict:
    data = {
        "syntax": "UBL",
        "seller_address": _address(root, "AccountingSupplierParty", cii=False),
        "seller_tax_id": _text(
            root, "AccountingSupplierParty", "Party", "PartyTaxScheme", "CompanyID"
        ),
        "type_code": (_text(root, "CreditNoteTypeCode") or "381")
        if _local_name(root.tag) == "CreditNote"
        else _text(root, "InvoiceTypeCode"),
        "buyer_address": _address(root, "AccountingCustomerParty", cii=False),
        "lines": _invoice_lines(root, cii=False),
        "discounts": _header_adjustments(root, cii=False),
        "delivery_references": _delivery_references(
            root, "DespatchDocumentReference", "ID"
        ),
        "profile": _text(root, "ProfileID"),
        "invoice_number": _text(root, "ID"),
        "invoice_date": _text(root, "IssueDate"),
        "seller_name": _text(
            root,
            "AccountingSupplierParty",
            "Party",
            "PartyLegalEntity",
            "RegistrationName",
        )
        or _text(
            root,
            "AccountingSupplierParty",
            "Party",
            "PartyName",
            "Name",
        ),
        "buyer_name": _text(
            root,
            "AccountingCustomerParty",
            "Party",
            "PartyLegalEntity",
            "RegistrationName",
        )
        or _text(
            root,
            "AccountingCustomerParty",
            "Party",
            "PartyName",
            "Name",
        ),
        "currency": _text(root, "DocumentCurrencyCode"),
        "line_total_amount": _text(root, "LegalMonetaryTotal", "LineExtensionAmount"),
        "tax_basis_total_amount": _text(
            root, "LegalMonetaryTotal", "TaxExclusiveAmount"
        ),
        "tax_total_amount": _text(root, "TaxTotal", "TaxAmount"),
        "grand_total_amount": _text(root, "LegalMonetaryTotal", "TaxInclusiveAmount"),
        "due_payable_amount": _text(root, "LegalMonetaryTotal", "PayableAmount"),
        "tax_breakdown": _parse_ubl_tax_breakdown(root),
    }
    return _compact(data)


def _parse_cii_tax_breakdown(root: ElementTree.Element) -> list[dict[str, str]]:
    settlement = _find_descendant(root, "ApplicableHeaderTradeSettlement")
    if settlement is None:
        return []

    rows = []
    for tax in _iter_descendants(settlement, "ApplicableTradeTax"):
        net_amount = _text(tax, "BasisAmount")
        if not net_amount:
            continue
        rows.append(
            {
                "category": _text(tax, "CategoryCode"),
                "rate": _text(tax, "RateApplicablePercent"),
                "net_amount": net_amount,
                "tax_amount": _text(tax, "CalculatedAmount"),
            }
        )
    return _compact_tax_breakdown(rows)


def _parse_ubl_tax_breakdown(root: ElementTree.Element) -> list[dict[str, str]]:
    rows = []
    for subtotal in _iter_descendants(root, "TaxSubtotal"):
        net_amount = _text(subtotal, "TaxableAmount")
        if not net_amount:
            continue
        category = _find_child(subtotal, "TaxCategory")
        rows.append(
            {
                "category": _text(category, "ID") if category is not None else "",
                "rate": _text(category, "Percent") if category is not None else "",
                "net_amount": net_amount,
                "tax_amount": _text(subtotal, "TaxAmount"),
            }
        )
    return _compact_tax_breakdown(rows)


def _compact_tax_breakdown(rows: list[dict[str, str]]) -> list[dict[str, str]]:
    grouped: dict[tuple[str, str], dict[str, str]] = {}
    for row in rows:
        key = (row.get("category", ""), row.get("rate", ""))
        current = grouped.setdefault(
            key,
            {
                "category": row.get("category", ""),
                "rate": row.get("rate", ""),
                "net_amount": "0",
                "tax_amount": "0",
            },
        )
        current["net_amount"] = _sum_amounts(
            current.get("net_amount", ""),
            row.get("net_amount", ""),
        )
        current["tax_amount"] = _sum_amounts(
            current.get("tax_amount", ""),
            row.get("tax_amount", ""),
        )

    return [_compact(row) for row in grouped.values()]


def _sum_amounts(first: str, second: str) -> str:
    try:
        value = Decimal(first or "0") + Decimal(second or "0")
    except InvalidOperation:
        return second or first
    return format(value, "f")


def _text(root: ElementTree.Element, *path: str) -> str:
    element = root
    for name in path:
        element = _find_child(element, name)
        if element is None:
            return ""
    return (element.text or "").strip()


def _find_child(
    element: ElementTree.Element,
    local_name: str,
) -> ElementTree.Element | None:
    for child in element:
        if _local_name(child.tag) == local_name:
            return child
    return None


def _find_descendant(
    element: ElementTree.Element,
    local_name: str,
) -> ElementTree.Element | None:
    for descendant in element.iter():
        if _local_name(descendant.tag) == local_name:
            return descendant
    return None


def _iter_descendants(
    element: ElementTree.Element,
    local_name: str,
):
    for descendant in element.iter():
        if _local_name(descendant.tag) == local_name:
            yield descendant


def _local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].split(":", 1)[-1]


def _compact(data: dict) -> dict:
    return {key: value for key, value in data.items() if value not in ("", None)}
