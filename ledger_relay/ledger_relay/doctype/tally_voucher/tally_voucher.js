frappe.ui.form.on("Tally Voucher", {
	refresh(frm) {
		frm.disable_save();
		const field = frm.fields_dict.lines_html.$wrapper.empty();
		const voucher = JSON.parse(frm.doc.content || "null");
		if (voucher) {
			const table = $(
				`<table class="table table-bordered"><thead><tr>
					<th></th><th class="text-right"></th><th class="text-right"></th>
				</tr></thead><tbody></tbody></table>`
			);
			table.find("th").each((i, e) => $(e).text([__("Ledger"), __("Debit"), __("Credit")][i]));
			for (const { ledger, amount, bills } of voucher.lines) {
				const row = $("<tr>").appendTo(table.find("tbody"));
				const cell = $("<td>").text(ledger).appendTo(row);
				for (const bill of bills || []) {
					$('<div class="text-muted small">').text(`${bill.type} ${bill.name}`).appendTo(cell);
				}
				for (const value of [amount, -amount]) {
					$('<td class="text-right">')
						.text(value > 0 ? format_currency(value, frm.doc.currency) : "")
						.appendTo(row);
				}
			}
			table.appendTo(field);
			$('<p class="text-muted">').text(voucher.text).appendTo(field);
		}
		if (frm.doc.status === "Failed") {
			frm.add_custom_button(__("Send again"), async () => {
				await frappe.call({
					method: "ledger_relay.sync.send_again",
					type: "POST",
					args: { names: [frm.docname] },
				});
				frm.reload_doc();
			});
		}
		if (["Failed", "In Tally"].includes(frm.doc.status) && frm.doc.present) {
			frm.add_custom_button(__("It is gone from Tally"), () =>
				frappe.confirm(
					__("Go on only if this voucher is not in Tally. If ERPNext still has the document, it is sent again."),
					async () => {
						await frappe.call({
							method: "ledger_relay.sync.mark_gone",
							type: "POST",
							args: { names: [frm.docname] },
						});
						frm.reload_doc();
					}
				)
			);
		}
	},
});
