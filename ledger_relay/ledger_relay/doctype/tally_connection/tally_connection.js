const is_open = (frm) => {
	const [view, doctype, name] = frappe.get_route();
	return view === "Form" && doctype === frm.doctype && name === frm.docname;
};

const save_file = ({ filename, content }) => {
	const bytes = Uint8Array.from(atob(content), (c) => c.charCodeAt(0));
	const link = document.createElement("a");
	link.href = URL.createObjectURL(new Blob([bytes], { type: "application/zip" }));
	link.download = filename;
	link.click();
	setTimeout(() => URL.revokeObjectURL(link.href), 10000);
};

const call = (frm, method, freeze = true) =>
	frappe.call({
		method: `ledger_relay.api.connection.${method}`,
		type: method === "get_status" ? "GET" : "POST",
		args: { connection: frm.docname },
		freeze,
	});

frappe.ui.form.on("Tally Connection", {
	refresh(frm) {
		clearInterval(frm.ledger_relay_timer);
		if (frm.is_new()) return;
		frm.trigger("show_setup");
		frm.trigger("update_status");
		frm.ledger_relay_timer = setInterval(() => {
			if (is_open(frm) && !document.hidden) frm.trigger("update_status");
		}, 10000);

		frm.add_custom_button(__("Ledger names"), async () => {
			if (frm.is_dirty()) await frm.save();
			await call(frm, "prepare_ledgers");
			frappe.set_route("List", "Tally Ledger", { connection: frm.docname });
		});
		frm.add_custom_button(__("Vouchers"), () =>
			frappe.set_route("List", "Tally Voucher", { connection: frm.docname })
		);
		if (frm.doc.way === "Agent") {
			frm.add_custom_button(__("Compare with Tally"), () =>
				frappe.new_doc("Tally Check", { connection: frm.docname })
			);
		}
		if (frm.doc.sending) {
			frm.add_custom_button(__("Look for changes now"), async () => {
				await call(frm, "look_now");
				frappe.show_alert({ message: __("Looking through the books"), indicator: "blue" });
			});
		}
	},

	way: (frm) => !frm.is_new() && frm.trigger("show_setup"),

	show_setup(frm) {
		const field = frm.fields_dict.setup_html.$wrapper.empty().addClass("mb-4");
		const text = (message) => $("<p>").text(message).appendTo(field);
		const button = (label, action) =>
			$('<button class="btn btn-primary btn-sm">').text(label).appendTo(field).on("click", action);

		if (frm.doc.way === "File") {
			text(
				__(
					"The download holds everything that is new or changed since the last one. Import it in Tally the same day, and only once."
				)
			);
			button(__("Download for Tally"), async () => {
				if (frm.is_dirty()) await frm.save();
				const { message } = await call(frm, "make_file");
				save_file(message);
				frm.reload_doc();
			});
			return;
		}
		text(
			__(
				"Download the agent on the computer that has Tally, unpack it and follow README.txt. The download contains a new key, so an agent that is already running for this company has to be replaced by the new one."
			)
		);
		button(__("Download the agent"), () => {
			const download = async () => {
				if (frm.is_dirty()) await frm.save();
				const { message } = await call(frm, "make_package");
				save_file(message);
				frm.reload_doc();
			};
			if (frm.ledger_relay_status?.online) {
				frappe.confirm(
					__("An agent is connected now. It stops working when you download a new one. Go on?"),
					download
				);
			} else {
				download();
			}
		});
	},

	async update_status(frm) {
		const { message } = await call(frm, "get_status", false);
		if (!is_open(frm) || !message) return;
		frm.ledger_relay_status = message;
		const { counts } = message;
		const waiting = (counts.Waiting || 0) + (counts.Sending || 0);
		const parts = [__("{0} in Tally", [counts["In Tally"] || 0])];
		if (waiting) parts.push(__("{0} waiting", [waiting]));
		if (counts.Held) parts.push(__("{0} held back", [counts.Held]));
		if (counts.Failed) parts.push(__("{0} failed", [counts.Failed]));
		frm.dashboard.clear_headline();
		frm.dashboard.set_headline(
			frappe.utils.escape_html(__("Vouchers") + ": " + parts.join(", ")),
			counts.Failed ? "red" : "blue"
		);
		if (frm.doc.way === "Agent") {
			frm.page.set_indicator(
				message.online ? __("Online") : __("Offline"),
				message.online ? "green" : "red"
			);
			for (const field of ["tally_state", "last_contact", "platform", "agent_version"]) {
				if (frm.doc[field] !== message[field]) {
					frm.doc[field] = message[field];
					frm.refresh_field(field);
				}
			}
		}
	},
});
