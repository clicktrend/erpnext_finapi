// Copyright (c) 2026, Adomio and contributors
// For license information, please see license.txt

frappe.ui.form.on("finAPI Transaction Match", {
	refresh(frm) {
		frm.disable_save();
		const decide = (method, label, question) =>
			frm.add_custom_button(label, () =>
				frappe.confirm(question, () =>
					frappe.call({
						method: `erpnext_finapi.erpnext_finapi.doctype.finapi_transaction_match.finapi_transaction_match.${method}`,
						args: { name: frm.doc.name },
						freeze: true,
						callback: () => frm.reload_doc(),
					})
				)
			);

		if (frm.doc.status === "Open") {
			frm.set_intro(
				__(
					"Compare the fetched transaction with the linked Bank Transaction. Nothing has been created yet."
				),
				"orange"
			);
			decide("is_same", __("Is the same"), __("Do not create this transaction?"));
		}
		if (frm.doc.status === "Open" || frm.doc.status === "Known") {
			decide("is_new", __("Is a new one"), __("Create this as a further Bank Transaction?"));
		}
	},
});
