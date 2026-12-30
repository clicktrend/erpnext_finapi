// Copyright (c) 2026, Adomio and contributors
// For license information, please see license.txt

frappe.listview_settings["finAPI User"] = {
	add_fields: ["remote_status"],

	onload(listview) {
		if (!frappe.model.can_create("finAPI User")) return;

		listview.page.add_inner_button(__("Sync with finAPI"), () =>
			frappe.call({
				method: "erpnext_finapi.erpnext_finapi.doctype.finapi_user.finapi_user.sync_with_finapi",
				type: "POST",
				freeze: true,
				freeze_message: __("Reading users from finAPI…"),
				callback: (r) => {
					show_result((r.message || {}).results || []);
					listview.refresh();
				},
			})
		);
	},

	formatters: {
		setup_status(value) {
			const colour = { Connected: "green", "Credentials Only": "orange", External: "gray" }[value];
			return colour ? `<span class="indicator-pill ${colour}">${__(value)}</span>` : "";
		},
	},
};

function show_result(results) {
	const escape = frappe.utils.escape_html;
	const lines = results.map((res) => {
		const environment = `<b>${escape(res.environment)}</b>: `;
		if (res.error) return environment + escape(res.error);

		let line =
			environment +
			__("{0} new · {1} updated", [res.created.length, res.updated.length]);
		if (res.not_found.length) {
			line += "<br>" + __("No longer at finAPI: {0}", [escape(res.not_found.join(", "))]);
		}
		if (res.conflicts.length) {
			line +=
				"<br>" +
				__("Skipped, the name is taken by the other environment: {0}", [
					escape(res.conflicts.join(", ")),
				]);
		}
		return line;
	});
	const failed = results.some((res) => res.error || res.conflicts.length);

	frappe.msgprint({
		title: __("Sync with finAPI"),
		indicator: failed ? "orange" : "green",
		message: lines.join("<br><br>"),
	});
}
