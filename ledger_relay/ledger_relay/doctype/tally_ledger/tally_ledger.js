const GROUPS = [
	"Bank Accounts",
	"Bank OD A/c",
	"Branch / Divisions",
	"Capital Account",
	"Cash-in-Hand",
	"Current Assets",
	"Current Liabilities",
	"Deposits (Asset)",
	"Direct Expenses",
	"Direct Incomes",
	"Duties & Taxes",
	"Fixed Assets",
	"Indirect Expenses",
	"Indirect Incomes",
	"Investments",
	"Loans & Advances (Asset)",
	"Loans (Liability)",
	"Misc. Expenses (ASSET)",
	"Provisions",
	"Purchase Accounts",
	"Reserves & Surplus",
	"Sales Accounts",
	"Secured Loans",
	"Sundry Creditors",
	"Sundry Debtors",
	"Suspense A/c",
	"Unsecured Loans",
];

frappe.ui.form.on("Tally Ledger", {
	setup(frm) {
		// Names that Tally does not have yet are fine. Frappe would empty the field.
		for (const field of ["ledger_name", "ledger_group"]) {
			frm.get_docfield(field).ignore_validation = 1;
		}
		frm.set_query("source_type", () => ({
			filters: { name: ["in", ["Account", "Customer", "Supplier", "Employee", "Shareholder"]] },
		}));
	},

	async refresh(frm) {
		frm.fields_dict.ledger_group.set_data(GROUPS);
		if (!frm.doc.connection) return;
		// The ledgers that Tally has, so that nobody has to type them.
		const { message } = await frappe.call({
			method: "ledger_relay.api.connection.get_ledger_choices",
			type: "GET",
			args: { connection: frm.doc.connection },
		});
		const names = message || [];
		frm.fields_dict.ledger_name.set_data(names);
		if (frm.is_new() || !names.length) return;
		const wanted = (frm.doc.ledger_name || "").toLowerCase();
		const there = names.some((name) => name.toLowerCase() === wanted);
		frm.page.set_indicator(
			there ? __("Exists in Tally") : __("New in Tally"),
			there ? "green" : "orange"
		);
	},
});
