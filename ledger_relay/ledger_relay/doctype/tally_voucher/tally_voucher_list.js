frappe.listview_settings["Tally Voucher"] = {
	hide_name_column: true,
	get_indicator(doc) {
		const color = {
			Waiting: "blue",
			Sending: "blue",
			"In Tally": "green",
			Failed: "red",
			Held: "orange",
			Cancelled: "gray",
			"Nothing to send": "gray",
		}[doc.status];
		return [__(doc.status), color, `status,=,${doc.status}`];
	},
	onload(list) {
		list.page.add_action_item(__("Send again"), async () => {
			const { message } = await frappe.call({
				method: "ledger_relay.sync.send_again",
				type: "POST",
				args: { names: list.get_checked_items(true) },
			});
			frappe.show_alert(__("{0} waiting to be sent", [message]));
			list.refresh();
		});
		list.page.add_action_item(__("They are gone from Tally"), () => {
			const names = list.get_checked_items(true);
			frappe.confirm(
				__("Go on only if these {0} vouchers are not in Tally. What ERPNext still has is sent again.", [
					names.length,
				]),
				async () => {
					const { message } = await frappe.call({
						method: "ledger_relay.sync.mark_gone",
						type: "POST",
						args: { names },
					});
					frappe.show_alert(__("{0} changed", [message]));
					list.refresh();
				}
			);
		});
	},
};
