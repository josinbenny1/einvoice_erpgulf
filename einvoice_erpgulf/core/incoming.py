"""Incoming (received) e-invoices: import into E-Invoice Incoming Invoice and
create Purchase Invoices from them."""
import frappe
import json
from frappe import _
from einvoice_erpgulf.core.provider_settings import get_active_provider_settings
from einvoice_erpgulf.core.registry import _providers, get_adapter


def _parse_with_adapter(company, invoice_json):
    """Read an incoming invoice JSON with the company's active provider's
    adapter. If that adapter can't find a supplier or lines in it (e.g. an
    older file from a different ASP), try the other registered adapters."""
    settings = get_active_provider_settings(company)
    tried = []

    def attempt(adapter):
        try:
            parsed = adapter.parse_incoming_invoice(invoice_json) or {}
        except (NotImplementedError, frappe.ValidationError):
            return None
        if (parsed.get("supplier_name") or parsed.get("vat_number")) and parsed.get("lines"):
            return parsed
        return None

    active = get_adapter(settings)
    tried.append(active.__class__)
    parsed = attempt(active)
    if parsed:
        return parsed

    # Other adapters of the same country (an older file from a previous provider)
    for dotted_path in _providers().get(active.profile.country_code, {}).values():
        adapter_class = frappe.get_attr(dotted_path)
        if adapter_class in tried:
            continue
        tried.append(adapter_class)
        parsed = attempt(adapter_class(settings, active.profile))
        if parsed:
            return parsed

    frappe.throw(_("Could not read supplier and invoice lines from this JSON file with any provider."))


def _payment_means_option(code):
    """Bare payment means code ("1", "30") -> the matching option of the
    Purchase Invoice Payment Means Codes field ("1 - Instrument not
    defined"). Returns None if the field or a matching option doesn't exist."""
    if not code:
        return None
    field = frappe.get_meta("Purchase Invoice").get_field("custom_payment_means_codes")
    if not field:
        return None

    code = str(code).strip()
    for option in (field.options or "").split("\n"):
        option = option.strip()
        if option == code or option.split(" - ", 1)[0].strip() == code:
            return option
    return None


SUMMARY_FIELDS = {
    "supplier_name": "supplier_name",
    "supplier_trn": "vat_number",
    "supplier_invoice_no": "invoice_number",
    "invoice_date": "posting_date",
    "currency": "currency",
    "grand_total": "grand_total",
}


def set_incoming_summary(incoming_name, parsed):
    """Copy what an adapter read from the received document (supplier, TRN,
    invoice number, date, currency, total) onto the Incoming Invoice."""
    values = {field: parsed.get(key) for field, key in SUMMARY_FIELDS.items() if parsed.get(key) not in (None, "")}
    if values:
        frappe.db.set_value("E-Invoice Incoming Invoice", incoming_name, values)


def _linked_purchase_invoice(incoming):
    """The live (not cancelled) Purchase Invoice of this Incoming Invoice, if any."""
    name = incoming.get("purchase_invoice")
    if name and frappe.db.get_value("Purchase Invoice", name, "docstatus") in (0, 1):
        return name
    return None


def _link(incoming, purchase_invoice):
    """Link both ways. The Purchase Invoice's Document ID becomes the received
    document's id, which is also what "Match & Approve" looks for."""
    other = frappe.db.get_value(
        "E-Invoice Incoming Invoice",
        {"purchase_invoice": purchase_invoice, "name": ["!=", incoming.name]}, "name",
    )
    if other:
        frappe.throw(_("Purchase Invoice {0} is already linked to received e-invoice {1}.").format(purchase_invoice, other))
    frappe.db.set_value(
        "E-Invoice Incoming Invoice", incoming.name, {"purchase_invoice": purchase_invoice, "status": "Submitted"}
    )
    frappe.db.set_value(
        "Purchase Invoice", purchase_invoice, "custom_document_id", incoming.document_id, update_modified=False
    )


def match_purchase_invoice(incoming_name):
    """Link an Incoming Invoice to the Purchase Invoice someone already entered
    for it: same supplier (Supplier Tax ID = seller TRN) and Supplier Invoice
    No. Links only when exactly one fits. Returns its name or None."""
    incoming = frappe.get_doc("E-Invoice Incoming Invoice", incoming_name)
    if _linked_purchase_invoice(incoming):
        return incoming.purchase_invoice
    if not incoming.get("supplier_trn") or not incoming.get("supplier_invoice_no"):
        return None
    suppliers = frappe.get_all("Supplier", filters={"tax_id": incoming.supplier_trn}, pluck="name")
    if not suppliers:
        return None
    matches = frappe.get_all(
        "Purchase Invoice",
        filters={"supplier": ["in", suppliers], "bill_no": incoming.supplier_invoice_no, "docstatus": ["<", 2]},
        pluck="name",
    )
    taken = set(frappe.get_all(
        "E-Invoice Incoming Invoice", filters={"purchase_invoice": ["in", matches]}, pluck="purchase_invoice"
    )) if matches else set()
    matches = [name for name in matches if name not in taken]
    if len(matches) != 1:
        return None
    _link(incoming, matches[0])
    return matches[0]


@frappe.whitelist(methods=["POST"])
def link_purchase_invoice(incoming_invoice: str, purchase_invoice: str):
    """Link a Purchase Invoice that was entered by hand to the e-invoice
    received for it. Needs write permission on the Purchase Invoice.
    bench --site <site> execute einvoice_erpgulf.core.incoming.link_purchase_invoice
      --kwargs "{'incoming_invoice': '<id>', 'purchase_invoice': '<name>'}" """
    pi = frappe.get_doc("Purchase Invoice", purchase_invoice)
    pi.check_permission("write")
    if pi.docstatus == 2:
        frappe.throw(_("Purchase Invoice {0} is cancelled.").format(purchase_invoice))
    incoming = frappe.get_doc("E-Invoice Incoming Invoice", incoming_invoice)
    current = _linked_purchase_invoice(incoming)
    if current and current != purchase_invoice:
        frappe.throw(_("Received e-invoice {0} is already linked to Purchase Invoice {1}.").format(incoming.name, current))
    _link(incoming, purchase_invoice)
    return {"incoming_invoice": incoming.name, "purchase_invoice": purchase_invoice}


def _item_tax_template(company, tax_account, rate):
    """An Item Tax Template of this company that sets tax_account to rate."""
    for name in frappe.get_all("Item Tax Template", filters={"company": company, "disabled": 0}, pluck="name"):
        if frappe.db.exists("Item Tax Template Detail", {"parent": name, "tax_type": tax_account, "tax_rate": rate}):
            return name
    return None


def _item_for_line(line, supplier):
    """Our Item for a received line: the supplier's item code (Item Supplier),
    then an Item with that code, then the item name, then the description."""
    code = line.get("item_code")
    if code:
        item = frappe.db.get_value("Item Supplier", {"supplier": supplier, "supplier_part_no": code}, "parent")
        if item or frappe.db.exists("Item", code):
            return item or code
    name = line.get("name") or line.get("description")
    return (
        frappe.db.get_value("Item", {"item_name": name}, "name")
        or frappe.db.get_value("Item", {"description": line.get("description")}, "name")
    )


@frappe.whitelist()
def get_fta_incoming_invoices():
    """Fetch E-Invoice Incoming Invoice with status Not Submitted"""
    frappe.has_permission("Purchase Invoice", "create", throw=True)
    fta_invoices = frappe.db.get_all(
        'E-Invoice Incoming Invoice',
        filters={'status': 'Not Submitted'},
        fields=['name', 'document_id', 'incoming_invoice_file']
    )
    return fta_invoices


@frappe.whitelist()
def create_purchase_invoice_from_fta(docname: str, supplier: str | None = None):
    """
    Read the JSON file from E-Invoice Incoming Invoice doc
    and create a Purchase Invoice from it as Draft. ``supplier`` is the user's
    choice when none could be found by TRN or name. Never submits.
    """
    frappe.has_permission("Purchase Invoice", "create", throw=True)
    chosen_supplier = supplier
    try:
        # 1. Get the E-Invoice Incoming Invoice doc
        uae_doc = frappe.get_doc("E-Invoice Incoming Invoice", docname)

        existing = _linked_purchase_invoice(uae_doc)
        if existing:
            frappe.throw(_("Purchase Invoice {0} already exists for this e-invoice.").format(existing))

        if not uae_doc.incoming_invoice_file:
            frappe.throw(_("No invoice file attached to this record"))

        # 2. Get file doc and read content
        try:
            file_doc = frappe.get_doc("File", {
                "file_url": uae_doc.incoming_invoice_file
            })
            file_content = file_doc.get_content()
        except Exception as e:
            frappe.throw(_(f"Could not read file: {str(e)}"))

        if isinstance(file_content, bytes):
            file_content = file_content.decode("utf-8")

        try:
            invoice_json = json.loads(file_content)
        except Exception as e:
            frappe.throw(_(f"Invalid JSON file: {str(e)}"))

        # 3. Let the provider's adapter read its own JSON format
        company = (
            frappe.defaults.get_user_default("Company")
            or frappe.db.get_single_value("Global Defaults", "default_company")
        )
        if not company:
            frappe.throw(_("Set a default Company for your user before importing incoming invoices."))
        parsed = _parse_with_adapter(company, invoice_json)

        supplier_name = parsed.get("supplier_name")
        vat_number = parsed.get("vat_number")

        # Try to find supplier by VAT or name
        # supplier = None
        # if vat_number:
        #     supplier = frappe.db.get_value("Supplier", {"tax_id": vat_number}, "name")
        # if not supplier and supplier_name:
        #     supplier = frappe.db.get_value("Supplier", {"supplier_name": supplier_name}, "name")
        # if not supplier:
        #     frappe.throw(_(f"Supplier not found: {supplier_name} (VAT: {vat_number}). Please create the supplier first."))
                # Find supplier: VAT + name first, then VAT (only if unique), then name
        supplier = chosen_supplier if chosen_supplier and frappe.db.exists("Supplier", chosen_supplier) else None
        if not supplier and vat_number and supplier_name:
            supplier = frappe.db.get_value(
                "Supplier", {"tax_id": vat_number, "supplier_name": supplier_name}, "name"
            )
        if not supplier and vat_number:
            matches = frappe.get_all("Supplier", filters={"tax_id": vat_number}, pluck="name")
            if len(matches) == 1:
                supplier = matches[0]
            elif len(matches) > 1:
                frappe.throw(
                    _("More than one supplier has VAT {0}: {1}. The incoming invoice is from <b>{2}</b>. "
                      "Please make the supplier name match or correct the duplicate VAT numbers.").format(
                        vat_number, ", ".join(matches), supplier_name
                    ),
                    title=_("Duplicate Supplier VAT"),
                )
        if not supplier and supplier_name:
            supplier = frappe.db.get_value("Supplier", {"supplier_name": supplier_name}, "name")
        if not supplier:
            # Not an error to log: the form asks the user to pick or create one.
            return {
                "error": True,
                "needs_supplier": True,
                "supplier_name": supplier_name,
                "vat_number": vat_number,
                "message": _("Supplier not found: {0} (VAT: {1}). Choose the supplier, or create it first.").format(
                    supplier_name, vat_number
                ),
            }

        # 4. Create Purchase Invoice
        pi = frappe.new_doc("Purchase Invoice")
        pi.company = company
        pi.supplier = supplier
        pi.posting_date = parsed.get("posting_date")
        pi.due_date = parsed.get("due_date")
        pi.currency = parsed.get("currency") or "AED"
        if parsed.get("invoice_number"):  # the supplier's own invoice number and date
            pi.bill_no = parsed.get("invoice_number")
            pi.bill_date = parsed.get("posting_date")
        # update_stock removed — avoids stock account/warehouse mismatch error

        # Set document identifier if custom field exists
        if frappe.db.exists("Custom Field", {"dt": "Purchase Invoice", "fieldname": "custom_document_id"}):
            # Same Document ID as the E-Invoice Incoming Invoice record, so
            # "Match & Approve" can find it again.
            pi.custom_document_id = uae_doc.document_id or parsed.get("document_id")

        # Exchange rate
        if parsed.get("conversion_rate"):
            pi.conversion_rate = parsed.get("conversion_rate")

        # 5. Account lookups for this company
        # Get default expense account (Cost of Goods Sold)
        expense_account = frappe.db.get_value(
            "Account",
            {
                "account_type": "Cost of Goods Sold",
                "company": company,
                "is_group": 0
            },
            "name"
        )

        # Fallback expense account if not found
        if not expense_account:
            expense_account = frappe.db.get_value(
                "Account",
                {
                    "account_name": "Cost of Goods Sold",
                    "company": company
                },
                "name"
            )

        # 6. Add invoice lines as items
        invoice_lines = parsed.get("lines") or []

        if not invoice_lines:
            frappe.throw(_("No invoice lines found in the JSON file"))

        # 7. Taxes: one VAT row at the highest rate on the invoice; a line at
        # another rate (zero-rated, exempt, out of scope) overrides it for itself.
        rates = [float(line.get("vat_rate") if line.get("vat_rate") is not None else 5) for line in invoice_lines]
        vat_rate = max(rates)
        tax_account = frappe.db.get_value(
            "Account",
            {"account_name": "VAT 5%", "company": company},
            "name"
        )
        if not tax_account:
            # No account by that name: the account of the company's default
            # Purchase Taxes and Charges Template.
            template = frappe.db.get_value(
                "Purchase Taxes and Charges Template", {"company": company, "is_default": 1, "disabled": 0}, "name"
            )
            if template:
                tax_account = frappe.db.get_value(
                    "Purchase Taxes and Charges",
                    {"parent": template, "parenttype": "Purchase Taxes and Charges Template"},
                    "account_head", order_by="idx",
                )
        notes = []
        if vat_rate > 0 and not tax_account:
            notes.append(_(
                "No VAT account found for {0} (an account named VAT 5%, or a default Purchase Taxes and "
                "Charges Template): add the tax row yourself."
            ).format(company))

        unmatched = []
        for line, line_rate in zip(invoice_lines, rates):
            item_code = _item_for_line(line, supplier)
            if not item_code:  # left for the user to choose on the draft
                unmatched.append(line.get("name") or line.get("description") or "?")

            row = {
                "item_code": item_code,
                "item_name": line.get("name") or line.get("description"),
                "description": line.get("description") or line.get("name"),
                "qty": line.get("qty") or 1,
                "uom": line.get("uom") or "Nos",
                "rate": line.get("rate") or 0,
                "amount": line.get("amount") or 0,
                "expense_account": expense_account,
            }
            if tax_account and vat_rate > 0 and line_rate != vat_rate:
                # ERPNext takes a line's own rate from its Item Tax Template.
                template = _item_tax_template(company, tax_account, line_rate)
                if template:
                    row["item_tax_template"] = template
                    row["item_tax_rate"] = json.dumps({tax_account: line_rate})
                else:
                    notes.append(_(
                        "{0} is at {1}% VAT (category {2}) but no Item Tax Template of {3} sets {4} to that "
                        "rate: set the tax on that line."
                    ).format(row["item_name"], line_rate, line.get("tax_category") or "-", company, tax_account))
            pi.append("items", row)
        if unmatched:
            notes.append(_("No Item found for: {0}. Choose the item on those lines.").format(", ".join(unmatched)))

        if tax_account and vat_rate > 0:
            pi.append("taxes", {
                "charge_type": "On Net Total",
                "account_head": tax_account,
                "rate": vat_rate,
                "description": f"VAT {vat_rate}%"
            })

        # 8. Payment means - the JSON gives a bare code ("1"), the field
        # needs the full option ("1 - Instrument not defined")
        pm_option = _payment_means_option(parsed.get("payment_means_code"))
        if pm_option:
            pi.custom_payment_means_codes = pm_option

        # 9. Insert as Draft only — never 
        if uae_doc.submit_response:
            try:
                response_data = json.loads(uae_doc.submit_response)
            except Exception:
                response_data = {}
            if not isinstance(response_data, dict):
                response_data = {}
            data = response_data.get("data") if isinstance(response_data.get("data"), dict) else {}

            reporting_status = data.get("reporting_status") or response_data.get("reporting_status")
            invoice_status = response_data.get("status") or data.get("status")
            if not isinstance(reporting_status, str):
                reporting_status = None
            if not isinstance(invoice_status, str):
                invoice_status = None
            if reporting_status:
                pi.custom_reporting_status = reporting_status.title()

            if invoice_status:
                pi.custom_einvoice_status = invoice_status.title()

    
        pi.flags.ignore_permissions = True
        pi.flags.ignore_mandatory = True
        pi.insert()

        # Charges or allowances on the whole document (delivery, discount) are
        # not lines, so they are not imported: say so when the totals differ.
        expected = parsed.get("grand_total")
        if expected and abs(float(pi.grand_total or 0) - float(expected)) > 0.01:
            notes.append(_(
                "The draft totals {0} but the e-invoice totals {1}: document-level charges, allowances or "
                "tax are not imported. Check it before submitting."
            ).format(pi.grand_total, expected))

        # 10. Update Incoming Invoice status and link the two
        frappe.db.set_value(
            "E-Invoice Incoming Invoice", docname, {"status": "Submitted", "purchase_invoice": pi.name}
        )
        frappe.db.commit()  # nosemgrep

        return {
            "purchase_invoice": pi.name,
            "notes": notes,
            "message": " ".join([f"Purchase Invoice {pi.name} created successfully as Draft."] + notes)
        }
    except Exception as e:
        frappe.log_error(frappe.get_traceback(), "create_purchase_invoice_from_fta")
        return {
            "error": True,
            "message": str(e)
        }