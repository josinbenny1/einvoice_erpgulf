// Copyright (c) 2026, erpgulf.com and contributors
// For license information, please see license.txt

// frappe.ui.form.on("E-Invoice Incoming Invoice", {
// 	refresh(frm) {

// 	},
// });

// Create Purchase Invoice: a draft from the received e-invoice. Never submitted here.
frappe.ui.form.on("E-Invoice Incoming Invoice", {
	refresh(frm) {
		if (frm.is_new()) return;
		if (frm.doc.purchase_invoice) {
			frm.add_custom_button(__("Open Purchase Invoice"), () =>
				frappe.set_route("Form", "Purchase Invoice", frm.doc.purchase_invoice)
			);
			return;
		}
		if (!frm.doc.incoming_invoice_file || !frappe.model.can_create("Purchase Invoice")) return;
		frm.add_custom_button(__("Create Purchase Invoice"), () => create_purchase_invoice(frm));
	},
});

function create_purchase_invoice(frm, supplier) {
	frappe.call({
		method: "einvoice_erpgulf.core.incoming.create_purchase_invoice_from_fta",
		args: { docname: frm.doc.name, supplier: supplier || null },
		freeze: true,
		freeze_message: __("Creating Purchase Invoice..."),
		callback(r) {
			const res = r.message || {};
			if (res.needs_supplier) {
				// No supplier with this TRN or name: let the user pick one (or create it first).
				frappe.prompt(
					[{ fieldname: "supplier", fieldtype: "Link", options: "Supplier", label: __("Supplier"), reqd: 1,
						description: frappe.utils.escape_html(res.message || "") }],
					(values) => create_purchase_invoice(frm, values.supplier),
					__("Choose the Supplier"),
					__("Create Purchase Invoice")
				);
			} else if (res.error) {
				frappe.msgprint({ title: __("Not created"), indicator: "red", message: frappe.utils.escape_html(res.message || "") });
			} else if (res.purchase_invoice) {
				frappe.show_alert({ message: frappe.utils.escape_html(res.message || ""), indicator: "green" }, 10);
				frappe.set_route("Form", "Purchase Invoice", res.purchase_invoice);
			}
		},
	});
}
