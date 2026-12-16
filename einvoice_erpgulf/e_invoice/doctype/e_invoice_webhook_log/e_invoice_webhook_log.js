// Copyright (c) 2026, erpgulf.com and contributors
// For license information, please see license.txt

// frappe.ui.form.on("E-Invoice Webhook Log", {
// 	refresh(frm) {

// 	},
// });

// Reprocess: run the background job again from the stored payload (AZDAN rows).
frappe.ui.form.on("E-Invoice Webhook Log", {
	refresh(frm) {
		const done = ["processed", "duplicate", "skipped"].includes((frm.doc.processing_status || "").toLowerCase());
		const is_azdan = (frm.doc.webhook_response || "").includes("eventType");
		if (frm.is_new() || frm.doc.status !== "accepted" || done || !is_azdan || !frappe.user.has_role("System Manager")) {
			return;
		}
		frm.add_custom_button(__("Reprocess"), () => {
			frappe.call({
				method: "einvoice_erpgulf.countries.ae.providers.azdan.adapter.reprocess_webhook_logs",
				args: { log_name: frm.doc.name, now: 1 },
				freeze: true,
				freeze_message: __("Reprocessing..."),
				callback(r) {
					if (r.message) {
						frappe.show_alert(__("Queued: {0}, skipped: {1}", [r.message.queued, r.message.skipped]));
						frm.reload_doc();
					}
				},
			});
		});
	},
});
