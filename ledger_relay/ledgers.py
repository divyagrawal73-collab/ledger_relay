"""Which ledger of Tally an account, customer or supplier of ERPNext belongs to.

Each gets a Tally Ledger record the first time it is needed. The names in there never
change by themselves, and people can change them to match the ledgers their accountant has."""

import re

import frappe
from frappe.utils import flt

# The groups every Tally company has. Names as in Tally.
GROUPS = (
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
)
MONEY_GROUPS = ("Bank Accounts", "Bank OD A/c", "Cash-in-Hand")
PARTY_GROUPS = ("Sundry Debtors", "Sundry Creditors")

BY_ACCOUNT_TYPE = {
	"Bank": "Bank Accounts",
	"Cash": "Cash-in-Hand",
	"Tax": "Duties & Taxes",
	"Receivable": "Sundry Debtors",
	"Payable": "Sundry Creditors",
	"Fixed Asset": "Fixed Assets",
	"Capital Work in Progress": "Fixed Assets",
	"Accumulated Depreciation": "Fixed Assets",
	"Depreciation": "Indirect Expenses",
	"Round Off": "Indirect Expenses",
	"Cost of Goods Sold": "Direct Expenses",
	"Temporary": "Suspense A/c",
	# Tally keeps "Stock-in-Hand" for its own stock figures and takes no vouchers there.
	"Stock": "Current Assets",
	"Stock Received But Not Billed": "Current Liabilities",
}
BY_ROOT_TYPE = {
	"Asset": "Current Assets",
	"Liability": "Current Liabilities",
	"Equity": "Capital Account",
	"Income": "Indirect Incomes",
	"Expense": "Indirect Expenses",
}
# Words in the names of the account and the groups above it, the nearest first.
BY_WORDS = {
	"Asset": (
		("investment", "Investments"),
		("fixed asset", "Fixed Assets"),
		("deposit", "Deposits (Asset)"),
		("loan", "Loans & Advances (Asset)"),
	),
	"Liability": (
		("unsecured", "Unsecured Loans"),
		("secured", "Secured Loans"),
		("overdraft", "Bank OD A/c"),
		("duties", "Duties & Taxes"),
		("loan", "Loans (Liability)"),
		("provision", "Provisions"),
	),
	"Equity": (("retained", "Reserves & Surplus"), ("reserve", "Reserves & Surplus")),
	"Income": (("indirect", "Indirect Incomes"), ("direct", "Sales Accounts"), ("sales", "Sales Accounts")),
	"Expense": (("indirect", "Indirect Expenses"), ("direct", "Direct Expenses")),
}

EARLIER_PROFIT = "Profit of earlier years (ERPNext)"


class Ledgers:
	"""The ledgers of one connection, read once and filled up as needed."""

	def __init__(self, connection: str, company: str):
		self.connection = connection
		self.company = company
		self.read()

	def read(self) -> None:
		self.known = {
			(row.source_type, row.source_name): row
			for row in frappe.get_all(
				"Tally Ledger",
				filters={"connection": self.connection},
				fields=["name", "source_type", "source_name", "ledger_name", "ledger_group"],
			)
		}
		self.taken = {row.ledger_name.casefold() for row in self.known.values()}

	def get(self, account: str, party_type: str | None = None, party: str | None = None) -> dict:
		"""Entries of a customer or supplier go to a ledger of their own, as is usual in Tally."""
		key = (party_type, party) if party_type and party else ("Account", account)
		if key not in self.known:
			self.known[key] = self.add(*key, account)
		return self.known[key]

	def add(self, source_type: str, source_name: str, account: str) -> dict:
		if source_type == "Account":
			names, group = describe_account(source_name)
		else:
			names, group = describe_party(source_type, source_name, account)
		name = next((n for n in names if n.casefold() not in self.taken), None)
		number = 2
		while name is None or name.casefold() in self.taken:
			name = f"{names[-1]} {number}"
			number += 1
		doc = frappe.get_doc(
			{
				"doctype": "Tally Ledger",
				"connection": self.connection,
				"source_type": source_type,
				"source_name": source_name,
				"ledger_name": name,
				"ledger_group": group,
			}
		)
		doc.flags.ignore_links = True  # entries can outlive a customer
		doc.insert(ignore_permissions=True)
		self.taken.add(name.casefold())
		return frappe._dict(
			name=doc.name,
			source_type=source_type,
			source_name=source_name,
			ledger_name=name,
			ledger_group=group,
		)


def clean_name(name: str) -> str:
	"""Tally reads a line break or a double space as part of a name, and people cannot see it."""
	return re.sub(r"\s+", " ", re.sub(r"[\x00-\x1f\x7f]", " ", name or "")).strip()


def describe_account(account: str) -> tuple[list[str], str]:
	doc = frappe.get_cached_doc("Account", account)
	names = [clean_name(doc.account_name)]
	if doc.account_number:
		names.append(f"{names[0]} ({doc.account_number})")
	parents = [doc.account_name]
	parent = doc.parent_account
	while parent:
		row = frappe.get_cached_value("Account", parent, ["account_name", "parent_account"], as_dict=True)
		parents.append(row.account_name)
		parent = row.parent_account
	return names, suggest_group(doc.root_type, doc.account_type, parents)


def suggest_group(root_type: str, account_type: str | None, path: list[str]) -> str:
	if account_type in BY_ACCOUNT_TYPE:
		return BY_ACCOUNT_TYPE[account_type]
	for name in path:
		for word, group in BY_WORDS.get(root_type, ()):
			if word in name.lower():
				return group
	return BY_ROOT_TYPE.get(root_type, "Suspense A/c")


def describe_party(party_type: str, party: str, account: str) -> tuple[list[str], str]:
	title_field = {
		"Customer": "customer_name",
		"Supplier": "supplier_name",
		"Employee": "employee_name",
		"Shareholder": "title",
	}.get(party_type)
	title = clean_name((title_field and frappe.db.get_value(party_type, party, title_field)) or party)
	names = [title]
	if title != clean_name(party):
		names.append(f"{title} ({clean_name(party)})")
	names.append(f"{title} ({party_type})")
	receivable = frappe.get_cached_value("Account", account, "account_type") == "Receivable"
	return names, "Sundry Debtors" if receivable else "Sundry Creditors"


def make_all(connection: str) -> int:
	"""Make a record for every account and party that has entries, so that people can go
	through the names before anything is sent. Returns how many there are."""
	company, start = frappe.db.get_value("Tally Connection", connection, ["company", "start_date"])
	entry = frappe.qb.DocType("GL Entry")
	rows = (
		frappe.qb.from_(entry)
		.select(entry.account, entry.party_type, entry.party)
		.where((entry.company == company) & (entry.is_cancelled == 0) & (entry.posting_date >= start))
		.where(entry.voucher_type != "Period Closing Voucher")
		.groupby(entry.account, entry.party_type, entry.party)
		.orderby(entry.account, entry.party)
	).run(as_dict=True)
	ledgers = Ledgers(connection, company)
	for row in rows:
		ledgers.get(row.account, row.party_type, row.party)
	if frappe.db.get_value("Tally Connection", connection, "send_openings"):
		openings(connection, ledgers)
	return len(ledgers.known)


def openings(connection: str, ledgers: Ledgers | None = None) -> dict[str, dict]:
	"""The balances on the morning of the first day, for each ledger name: debit is positive.

	Profits that ERPNext has not closed into equity yet get a ledger of their own. Otherwise
	the opening balances of Tally would not add up."""
	company, start = frappe.db.get_value("Tally Connection", connection, ["company", "start_date"])
	ledgers = ledgers or Ledgers(connection, company)
	entry, account = frappe.qb.DocType("GL Entry"), frappe.qb.DocType("Account")
	from frappe.query_builder.functions import Sum

	rows = (
		frappe.qb.from_(entry)
		.join(account)
		.on(account.name == entry.account)
		.select(
			entry.account,
			entry.party_type,
			entry.party,
			account.root_type,
			Sum(entry.debit - entry.credit).as_("balance"),
		)
		.where((entry.company == company) & (entry.is_cancelled == 0) & (entry.posting_date < start))
		.groupby(entry.account, entry.party_type, entry.party, account.root_type)
	).run(as_dict=True)
	result, profit = {}, 0.0
	for row in rows:
		if not flt(row.balance, 2):
			continue
		if row.root_type in ("Income", "Expense"):
			profit += flt(row.balance, 2)
			continue
		ledger = ledgers.get(row.account, row.party_type, row.party)
		item = result.setdefault(ledger.ledger_name, {"group": ledger.ledger_group, "balance": 0.0})
		item["balance"] = flt(item["balance"] + flt(row.balance, 2), 2)
	if flt(profit, 2):
		result[EARLIER_PROFIT] = {"group": "Reserves & Surplus", "balance": flt(profit, 2)}
	return result
