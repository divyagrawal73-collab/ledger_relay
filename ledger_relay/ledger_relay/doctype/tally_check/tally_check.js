frappe.ui.form.on("Tally Check", {
	onload(frm) {
		if (!frm.is_new() || frm.doc.from_date) return;
		const today = frappe.datetime.get_today();
		frm.set_value("from_date", frappe.datetime.month_start(today));
		frm.set_value("to_date", today);
	},

	refresh(frm) {
		clearTimeout(frm.ledger_relay_timer);
		if (frm.is_new()) return;
		frm.disable_save();
		const { status, different } = frm.doc;
		const color = status === "Waiting" ? "blue" : status === "Failed" || different ? "red" : "green";
		const label =
			status !== "Finished" ? __(status) : different ? __("Differences: {0}", [different]) : __("The books agree");
		frm.page.set_indicator(label, color);
		if (status === "Waiting") {
			frm.set_intro(__("The agent is reading the vouchers in Tally. This page refreshes by itself."), "blue");
			frm.ledger_relay_timer = setTimeout(() => {
				const [view, doctype, name] = frappe.get_route();
				if (view === "Form" && doctype === frm.doctype && name === frm.docname) frm.reload_doc();
			}, 4000);
		}
	},
});
