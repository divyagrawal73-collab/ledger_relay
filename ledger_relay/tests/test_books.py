"""Real ERPNext documents, sent by the real agent to a stand-in for Tally.
In the end the balances on both sides have to be the same."""

import base64
import io
import json
import sys
import tempfile
import zipfile
from pathlib import Path
from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import add_days, flt, getdate, now_datetime

from ledger_relay import check, sync, vouchers
from ledger_relay.api import agent as api
from ledger_relay.api import connection as page
from ledger_relay.ledgers import EARLIER_PROFIT, Ledgers, clean_name, suggest_group

APP = Path(frappe.get_app_path("ledger_relay"))
sys.path[:0] = [str(APP / "public" / "agent"), str(APP.parent / "tests" / "agent")]

import agent as agent_program  # noqa: E402
from fake_tally import FakeTally  # noqa: E402

COMPANY = "Ledger Relay Test"
IN_TALLY = "Ledger Relay Test (Tally)"
CUSTOMER, SUPPLIER, ITEM, GOODS = "_LR Ada Käufer & Co", "_LR Tea Garden", "_LR Service", "_LR Tea"


class DirectSite:
	"""The site as the agent sees it, without a web server between them."""

	url = "http://test.localhost"

	def __init__(self, connection):
		self.connection = connection
		self.lose_answers = 0

	def poll(self, **data):
		data = json.loads(json.dumps(data))
		with patch.object(api, "get_connection", lambda: frappe.get_doc("Tally Connection", self.connection)):
			answer = api.poll(**data)
		if self.lose_answers:
			self.lose_answers -= 1
			raise agent_program.SiteError("The answer got lost")
		return json.loads(frappe.as_json(answer))


def ensure(doctype, name, **values):
	if not frappe.db.exists(doctype, name):
		frappe.get_doc({"doctype": doctype, **values}).insert(ignore_permissions=True)
	return name


def set_up_erpnext():
	"""A new site has no units, territories and the like until somebody went through the setup."""
	if frappe.db.count("Company"):
		return
	from frappe.desk.page.setup_wizard.setup_wizard import setup_complete

	year = getdate().year - (getdate().month < 4)
	setup_complete(
		{
			"currency": "INR",
			"full_name": "Test User",
			"company_name": "First Company",
			"company_abbr": "FC",
			"timezone": "Asia/Kolkata",
			"country": "India",
			"fy_start_date": f"{year}-04-01",
			"fy_end_date": f"{year + 1}-03-31",
			"language": "English",
			"email": "test@example.com",
			"password": "test",
			"chart_of_accounts": "Standard",
		}
	)
	frappe.set_user("Administrator")


class BooksTest(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		frappe.set_user("Administrator")
		set_up_erpnext()
		year = frappe.get_all("Fiscal Year", fields=["*"], order_by="year_start_date desc", limit=1)
		if not year or getdate(year[0].year_end_date) < getdate():
			today = getdate()
			start = today.replace(month=4, day=1, year=today.year - (today.month < 4))
			frappe.get_doc(
				{
					"doctype": "Fiscal Year",
					"year": f"{start.year}-{start.year + 1}",
					"year_start_date": start,
					"year_end_date": add_days(start.replace(year=start.year + 1), -1),
				}
			).insert()
			cls.start = start
		else:
			cls.start = getdate(year[0].year_start_date)
		ensure("Company", COMPANY, company_name=COMPANY, abbr="LRT", default_currency="INR", country="India")
		company = frappe.get_doc("Company", COMPANY)
		cls.receivable, cls.payable = company.default_receivable_account, company.default_payable_account
		cls.income, cls.expense = company.default_income_account, company.default_expense_account
		cls.center = company.cost_center
		cls.cash = cls.account("Cash")
		cls.bank = cls.make_account("LRT Bank", "Bank", "Bank Accounts")
		cls.tax = cls.make_account("Output Tax SGST", "Tax", "Duties and Taxes")
		cls.rent = cls.make_account("Office Rent Paid", None, "Indirect Expenses")
		cls.warehouse = frappe.db.get_value("Warehouse", {"company": COMPANY, "warehouse_name": "Stores"})
		groups = {d: frappe.db.get_value(d, {"is_group": 0}) for d in ("Customer Group", "Supplier Group", "Item Group", "Territory")}  # fmt: skip
		ensure("Customer", CUSTOMER, customer_name=CUSTOMER, customer_group=groups["Customer Group"], territory=groups["Territory"])  # fmt: skip
		ensure("Supplier", SUPPLIER, supplier_name=SUPPLIER, supplier_group=groups["Supplier Group"])
		for code, stock in ((ITEM, 0), (GOODS, 1)):
			ensure("Item", code, item_code=code, item_group=groups["Item Group"], stock_uom="Nos", is_stock_item=stock)  # fmt: skip
		ensure("Mode of Payment", "Cash", mode_of_payment="Cash", type="Cash")

	@classmethod
	def account(cls, name):
		return frappe.db.get_value("Account", {"company": COMPANY, "account_name": name, "is_group": 0})

	@classmethod
	def make_account(cls, name, account_type, parent):
		parent = frappe.db.get_value(
			"Account", {"company": COMPANY, "account_name": ["like", f"{parent}%"], "is_group": 1}
		)
		doc = frappe.get_doc(
			{
				"doctype": "Account",
				"account_name": name,
				"company": COMPANY,
				"parent_account": parent,
				"account_type": account_type,
			}
		)
		return cls.account(name) or doc.insert().name

	def setUp(self):
		frappe.db.savepoint("before_test")
		self.addCleanup(frappe.db.rollback, save_point="before_test")
		self.tally = FakeTally(IN_TALLY)
		self.addCleanup(self.tally.stop)
		folder = tempfile.TemporaryDirectory()
		self.addCleanup(folder.cleanup)
		self.con = frappe.get_doc(
			{
				"doctype": "Tally Connection",
				"company": COMPANY,
				"tally_company": IN_TALLY,
				"start_date": self.start,
				"sending": 1,
			}
		).insert()
		self.site = DirectSite(self.con.name)
		self.agent = agent_program.Agent(self.site, agent_program.Tally(self.tally.address), folder.name)

	# ---------------------------------------------------------- helpers

	def invoice(self, doctype="Sales Invoice", rate=100, item=ITEM, tax=0, **values):
		sale = doctype == "Sales Invoice"
		row = {"item_code": item, "qty": -1 if values.get("is_return") else 1, "rate": rate, "cost_center": self.center}  # fmt: skip
		row |= {"income_account": self.income} if sale else {"expense_account": self.expense}
		if item == GOODS:
			row["warehouse"] = self.warehouse
		doc = frappe.get_doc(
			{
				"doctype": doctype,
				"company": COMPANY,
				"customer" if sale else "supplier": CUSTOMER if sale else SUPPLIER,
				"debit_to" if sale else "credit_to": self.receivable if sale else self.payable,
				"currency": "INR",
				"set_posting_time": 1,
				"posting_date": self.start,
				"due_date": self.start,
				"cost_center": self.center,
				"items": [row],
				**values,
			}
		)
		if tax:
			doc.append(
				"taxes",
				{
					"charge_type": "Actual",
					"account_head": self.tax,
					"tax_amount": tax,
					"description": "Tax",
					"cost_center": self.center,
				},
			)
		doc.insert()
		doc.submit()
		return doc

	def journal(self, *lines, date=None):
		doc = frappe.get_doc(
			{
				"doctype": "Journal Entry",
				"company": COMPANY,
				"posting_date": date or self.start,
				"user_remark": "Test\nof  a journal",
				"cheque_no": "1",
				"cheque_date": self.start,
			}
		)
		for account, amount, *party in lines:
			doc.append(
				"accounts",
				{
					"account": account,
					"debit_in_account_currency": max(amount, 0),
					"credit_in_account_currency": max(-amount, 0),
					"cost_center": self.center,
					**(party[0] if party else {}),
				},
			)
		doc.insert()
		doc.submit()
		return doc

	def pay(self, invoice, amount=None):
		from erpnext.accounts.doctype.payment_entry.payment_entry import get_payment_entry

		doc = get_payment_entry(invoice.doctype, invoice.name, bank_account=self.bank)
		doc.posting_date = self.start
		doc.reference_no, doc.reference_date = "UTR-1", self.start
		if amount:
			doc.paid_amount = doc.received_amount = amount
			doc.references[0].allocated_amount = amount
		doc.insert()
		doc.submit()
		return doc

	def run_agent(self, rounds=8):
		for _ in range(rounds):
			try:
				if self.agent.poll():
					return
			except agent_program.SiteError:
				pass

	def sync(self):
		sync.scan(self.con.name)
		self.run_agent()

	def record(self, doc):
		return frappe.get_doc("Tally Voucher", {"connection": self.con.name, "reference_name": doc.name})

	def balances(self, until=None):
		"""What ERPNext says, under the names Tally uses."""
		ledgers = Ledgers(self.con.name, COMPANY)
		totals = {}
		for e in frappe.get_all(
			"GL Entry",
			filters={"company": COMPANY, "is_cancelled": 0},
			fields=["account", "party_type", "party", "debit", "credit"],
		):
			name = ledgers.get(e.account, e.party_type, e.party).ledger_name
			totals[name] = totals.get(name, 0) + e.debit - e.credit
		return {name: flt(total, 2) for name, total in totals.items() if abs(total) > 0.004}

	def assert_same_books(self):
		problems = frappe.get_all(
			"Tally Voucher",
			filters={"connection": self.con.name, "status": ["not in", ["In Tally", "Cancelled"]]},
			fields=["reference_name", "status", "message"],
		)
		self.assertEqual(problems, [])
		self.assertEqual(self.tally.balances(), self.balances())

	# ---------------------------------------------------------- sending

	def test_every_kind_of_document(self):
		sale = self.invoice(rate=1000, tax=180)
		refund = self.invoice(rate=100, is_return=1, return_against=sale.name)
		cash_sale = self.invoice(rate=250, is_pos=1, payments=[{"mode_of_payment": "Cash", "account": self.cash, "amount": 250}])  # fmt: skip
		purchase = self.invoice("Purchase Invoice", rate=333.33)
		sent_back = self.invoice("Purchase Invoice", rate=33.33, is_return=1, return_against=purchase.name)
		received = self.pay(sale, 500)
		paid = self.pay(purchase, 300)
		moved = self.journal((self.bank, 70), (self.cash, -70))
		rent = self.journal((self.rent, 40), (self.cash, -40))
		plain = self.journal((self.rent, 15.55), (self.tax, -15.55))
		self.sync()
		self.assert_same_books()
		expected = {
			sale: "Sales",
			refund: "Credit Note",
			cash_sale: "Sales",
			purchase: "Purchase",
			sent_back: "Debit Note",
			received: "Receipt",
			paid: "Payment",
			moved: "Contra",
			rent: "Payment",
			plain: "Journal",
		}
		types = {v["number"]: v["type"] for v in self.tally.live()}
		self.assertEqual(types, {doc.name: kind for doc, kind in expected.items()})
		ledger = self.tally.companies[IN_TALLY]["ledgers"][CUSTOMER.casefold()]
		self.assertEqual(ledger["group"], "Sundry Debtors")

	def test_stock_documents(self):
		self.invoice("Purchase Invoice", rate=60, item=GOODS, update_stock=1)
		self.invoice(rate=100, item=GOODS, update_stock=1)
		self.sync()
		self.assert_same_books()
		self.assertGreaterEqual(len(self.tally.balances()), 4)

	def test_bills(self):
		sale = self.invoice(rate=1000)
		payment = self.pay(sale, 400)
		self.sync()
		bills = {v["number"]: [b for line in v["lines"] for b in line[2]] for v in self.tally.live()}
		self.assertEqual(bills[sale.name], [("New Ref", sale.name, 1000.0)])
		self.assertEqual(bills[payment.name], [("Agst Ref", sale.name, -400.0)])

	def test_one_bill_against_another(self):
		a, b = self.invoice(rate=100), self.invoice(rate=100)
		who = {"party_type": "Customer", "party": CUSTOMER, "reference_type": "Sales Invoice"}
		doc = self.journal(
			(self.receivable, 30, who | {"reference_name": a.name}),
			(self.receivable, -30, who | {"reference_name": b.name}),
		)
		self.sync()
		self.assert_same_books()
		voucher = next(v for v in self.tally.live() if v["number"] == doc.name)
		self.assertEqual([line[1] for line in voucher["lines"]], [30.0, -30.0])

	def test_nothing_is_sent_twice(self):
		self.invoice()
		self.sync()
		imports = self.tally.imports
		sync.scan(self.con.name)
		sync.scan(self.con.name, everything=True)
		self.run_agent()
		self.assertEqual(self.tally.imports, imports)

	def test_answers_get_lost_everywhere(self):
		for number in range(5):
			self.invoice(rate=10 + number)
		self.tally.break_after, self.tally.break_before = 2, 1
		sync.scan(self.con.name)
		for _ in range(12):
			self.site.lose_answers = 1
			self.run_agent(rounds=3)
		self.assert_same_books()
		self.assertEqual(len(self.tally.live()), 5)
		self.assertEqual(len(self.tally.companies[IN_TALLY]["vouchers"]), 5)

	def test_cancelled_document(self):
		doc = self.invoice()
		self.sync()
		doc.cancel()
		self.sync()
		self.assertEqual(self.record(doc).status, "Cancelled")
		self.assertEqual(self.tally.live(), [])
		self.assert_same_books()

	def test_cancelled_before_it_was_sent(self):
		doc = self.invoice()
		sync.scan(self.con.name)
		doc.cancel()
		self.sync()
		self.assertEqual(self.record(doc).status, "Cancelled")
		self.assertEqual(self.tally.imports, 0)

	def test_changed_entries_replace_the_voucher(self):
		doc = self.invoice(rate=100)
		self.sync()
		frappe.db.sql(
			"update `tabGL Entry` set debit = debit * 2, credit = credit * 2, modified = %s where voucher_no = %s",
			(now_datetime(), doc.name),
		)
		self.sync()
		self.assertEqual([v["lines"][0][1] for v in self.tally.live()], [200.0])
		self.assertEqual(len(self.tally.companies[IN_TALLY]["vouchers"]), 2)
		self.assert_same_books()

	def test_changed_while_the_agent_has_it(self):
		doc = self.invoice(rate=100)
		sync.scan(self.con.name)
		self.agent.poll()
		self.agent.poll()  # sent, but not reported yet
		self.assertEqual(self.record(doc).status, "Sending")
		doc.cancel()
		self.sync()
		self.assertEqual(self.record(doc).status, "Cancelled")
		self.assertEqual(self.tally.live(), [])

	def test_one_broken_document_does_not_stop_the_others(self):
		bad, good = self.invoice(), self.invoice()
		build = sync.build

		def broken(con, ledgers, doctype, name):
			if name == bad.name:
				raise ValueError("<b>No such thing</b>")
			return build(con, ledgers, doctype, name)

		with patch.object(sync, "build", broken):
			self.sync()
		self.assertEqual(self.record(good).status, "In Tally")
		self.assertEqual(self.record(bad).status, "Failed")
		self.assertIn("No such thing", self.record(bad).message)
		self.assertEqual(sync.send_again([self.record(bad).name]), 1)
		self.sync()
		self.assertEqual(self.record(bad).status, "In Tally")

	def test_entries_without_their_document(self):
		doc = self.invoice()
		frappe.db.set_value("GL Entry", {"voucher_no": doc.name}, "voucher_no", "GONE-1")
		self.sync()
		self.assertEqual(self.record(frappe._dict(name="GONE-1")).status, "In Tally")

	def test_words_and_numbers_people_look_for(self):
		journal = json.loads(self.scanned(self.journal((self.rent, 40), (self.cash, -40))).content)
		self.assertEqual(journal["text"], "Test of a journal")
		self.assertEqual(journal["reference"], journal["name"])
		with patch.object(frappe.db, "get_value", return_value=" TG/77 "):
			self.assertEqual(vouchers.get_reference("Purchase Invoice", "PINV-1"), "TG/77")

	def scanned(self, doc):
		sync.scan(self.con.name)
		return self.record(doc)

	def test_voucher_was_deleted_in_tally(self):
		doc = self.invoice()
		self.sync()
		self.tally.companies[IN_TALLY]["vouchers"].clear()
		doc.cancel()
		self.sync()
		record = self.record(doc)
		self.assertEqual(record.status, "Failed")
		self.assertEqual(sync.mark_gone([record.name]), 1)
		self.assertEqual(self.record(doc).status, "Cancelled")
		self.assertEqual(sync.mark_gone([record.name]), 0)

		doc = self.invoice()
		self.sync()
		self.tally.companies[IN_TALLY]["vouchers"].clear()
		sync.mark_gone([self.record(doc).name])
		self.sync()
		self.assertEqual(self.record(doc).status, "In Tally")
		self.assertEqual(len(self.tally.live()), 1)

		# It was there all the time.
		sync.mark_gone([self.record(doc).name])
		self.sync()
		self.assertEqual(self.record(doc).status, "In Tally")
		self.assertEqual(len(self.tally.live()), 1)

	def test_failed_voucher_can_be_sent_again(self):
		doc = self.invoice()
		sync.scan(self.con.name)
		ledger = frappe.get_doc("Tally Ledger", {"connection": self.con.name, "source_name": self.income})
		ledger.ledger_group = "No such group"
		ledger.save()
		frappe.db.set_value("Tally Voucher", self.record(doc).name, {"status": "Failed"})
		sync.send_again([self.record(doc).name])
		self.run_agent()
		self.assertEqual(self.record(doc).status, "Failed")
		self.assertIn("No such group", self.record(doc).message)
		ledger.ledger_group, ledger.ledger_name = "Sales Accounts", "Tea sales"
		ledger.save()
		sync.send_again([self.record(doc).name])
		self.run_agent()
		self.assert_same_books()
		self.assertIn("Tea sales", self.tally.balances())

	def test_closed_books(self):
		doc = self.invoice()
		self.con.locked_until = self.start
		self.con.save()
		self.sync()
		self.assertEqual(self.record(doc).status, "Held")
		self.assertEqual(self.tally.imports, 0)
		self.con.locked_until = None
		self.con.save()
		self.sync()
		self.assert_same_books()

	def test_sending_is_off(self):
		self.con.sending = 0
		self.con.save()
		self.invoice()
		self.sync()
		self.assertEqual(self.tally.imports, 0)

	def test_another_agent_waits(self):
		self.invoice()
		sync.scan(self.con.name)
		self.assertEqual(len(sync.get_work(self.con.name, "one")), 1)
		self.assertEqual(sync.get_work(self.con.name, "two"), [])
		frappe.db.set_value("Tally Voucher", {"connection": self.con.name}, "handed_out", "2020-01-01")
		(step,) = sync.get_work(self.con.name, "two")
		self.assertTrue(step["look"])

	def test_year_end_closing_is_left_out(self):
		from ledger_relay.vouchers import LEFT_OUT

		self.assertIn("Period Closing Voucher", LEFT_OUT)

	# ---------------------------------------------------------- opening balances

	def test_opening_balances(self):
		before = add_days(self.start, -1)
		if not frappe.db.exists("Fiscal Year", {"year_end_date": before}):
			frappe.get_doc(
				{
					"doctype": "Fiscal Year",
					"year": "_LR before",
					"year_start_date": self.start.replace(year=self.start.year - 1),
					"year_end_date": before,
				}
			).insert()
		self.journal((self.cash, 900), (self.income, -900), date=before)
		self.journal((self.bank, 50), (self.cash, -50), date=before)
		self.invoice(rate=10)
		self.con.send_openings = 1
		self.con.save()
		self.sync()
		balances = self.tally.balances()
		self.assertEqual(balances.pop(EARLIER_PROFIT), -900.0)
		self.assertEqual(balances["LRT Bank"], 50.0)
		self.assertEqual(flt(sum(balances.values()), 2), 900.0)
		self.assertEqual(len(self.tally.live()), 1)
		self.assertTrue(frappe.db.get_value("Tally Connection", self.con.name, "openings_done"))

	# ---------------------------------------------------------- comparing

	def compare(self):
		doc = frappe.get_doc(
			{
				"doctype": "Tally Check",
				"connection": self.con.name,
				"from_date": self.start,
				"to_date": add_days(self.start, 20),
			}
		).insert()
		self.run_agent(12)
		return doc.reload() or doc

	def test_comparison_without_differences(self):
		self.invoice()
		self.invoice(posting_date=add_days(self.start, 10), due_date=add_days(self.start, 10))
		self.sync()
		doc = self.compare()
		self.assertEqual((doc.status, doc.equal, doc.different), ("Finished", 2, 0))

	def test_comparison_finds_everything(self):
		docs = [self.invoice(rate=100 + i) for i in range(5)]
		self.sync()
		vouchers = {v["number"]: v for v in self.tally.live()}
		changed, cancelled, deleted, moved, _same = docs
		name, amount, bills = vouchers[changed.name]["lines"][0]
		vouchers[changed.name]["lines"][0] = (name, amount - 1, bills)
		vouchers[cancelled.name]["cancelled"] = True
		del self.tally.companies[IN_TALLY]["vouchers"][vouchers[deleted.name]["id"]]
		vouchers[moved.name]["date"] = str(add_days(self.start, 9)).replace("-", "")
		vouchers[moved.name]["narration"] = "The accountant wrote something else"
		self.tally.next_id += 1
		self.tally.companies[IN_TALLY]["vouchers"][self.tally.next_id] = {
			**vouchers[changed.name],
			"id": self.tally.next_id,
			"number": "17",
			"narration": "Audit fee",
		}
		late = self.invoice(rate=7)
		sync.scan(self.con.name)
		frappe.db.set_value("Tally Voucher", self.record(late).name, {"status": "Failed", "message": "No"})
		doc = self.compare()
		kinds = {row.reference_name: row.kind for row in doc.rows}
		self.assertEqual(
			kinds,
			{
				changed.name: "Changed in Tally",
				cancelled.name: "Cancelled in Tally",
				deleted.name: "Not in Tally",
				moved.name: "Changed in Tally",
				late.name: "Not sent yet",
				None: "Only in Tally",
			},
		)
		self.assertEqual((doc.status, doc.equal, doc.different, len(doc.rows)), ("Finished", 1, 6, 6))
		notes = {row.reference_name: row.note for row in doc.rows}
		self.assertIn("99.00 Dr in Tally, 100.00 Dr in ERPNext", notes[changed.name])

	# ---------------------------------------------------------- files

	def import_file(self, answer):
		with zipfile.ZipFile(io.BytesIO(base64.b64decode(answer["content"]))) as z:
			for name in ("1-ledgers.xml", "2-vouchers.xml"):
				result = self.tally.answer(z.read(name).decode())
				self.assertIn("<ERRORS>0</ERRORS>", result, result)

	def daily(self, rounds=12):
		"""One daily comparison, and what the accounts managers were told about it."""
		told = []
		check.start_daily()
		with patch.object(check, "enqueue_create_notification", lambda users, log: told.append((users, log))):
			self.run_agent(rounds)
		(doc,) = frappe.get_all("Tally Check", filters={"connection": self.con.name}, fields=["*"], order_by="creation desc", limit=1)  # fmt: skip
		return doc, told

	def test_daily_comparison(self):
		self.con.update({"compare_daily": 1}).save()
		yesterday = add_days(getdate(), -1)
		docs = [self.invoice(posting_date=yesterday, due_date=yesterday, rate=100 + i) for i in range(2)]
		self.sync()
		doc, told = self.daily()
		self.assertEqual((doc.status, doc.equal, doc.different, doc.automatic), ("Finished", 2, 0, 1))
		self.assertEqual((doc.from_date, doc.to_date), (max(self.start, add_days(yesterday, -30)), yesterday))
		self.assertEqual(told, [])

		vouchers = {v["number"]: v for v in self.tally.live()}
		vouchers[docs[0].name]["cancelled"] = True
		doc, told = self.daily()
		self.assertEqual(doc.different, 1)
		((users, log),) = told
		self.assertEqual(log["document_name"], doc.name)
		self.assertNotIn(self.con.user, users)

		self.assertEqual(self.daily()[1], [])  # the same difference is not news
		check.start_daily()
		check.take_slice(self.con.name, check.next_slice(self.con.name) | {"error": "Tally said no"})
		self.assertEqual(self.daily()[1], [])  # nor after one that failed
		vouchers[docs[1].name]["cancelled"] = True
		doc, told = self.daily()
		self.assertEqual((doc.different, len(told)), (2, 1))

	def test_daily_comparison_reaches_the_accounts_manager(self):
		ensure("User", "ledger-relay-boss@example.com", email="ledger-relay-boss@example.com", first_name="Boss", send_welcome_email=0)  # fmt: skip
		frappe.get_doc("User", "ledger-relay-boss@example.com").add_roles("Accounts Manager")
		self.con.update({"compare_daily": 1}).save()
		yesterday = add_days(getdate(), -1)
		doc = self.invoice(posting_date=yesterday, due_date=yesterday)
		self.sync()
		next(v for v in self.tally.live() if v["number"] == doc.name)["cancelled"] = True
		check.start_daily()
		self.run_agent(12)
		name = frappe.db.get_value("Tally Check", {"connection": self.con.name})
		log = {"for_user": "ledger-relay-boss@example.com", "document_name": name}
		self.assertEqual(frappe.db.count("Notification Log", log), 1)

	def test_daily_comparisons_do_not_pile_up(self):
		check.start_daily()
		self.assertEqual(frappe.db.count("Tally Check", {"connection": self.con.name}), 0)  # not switched on
		self.con.update({"compare_daily": 1}).save()
		check.start_daily()
		check.start_daily()
		(name,) = frappe.get_all("Tally Check", filters={"connection": self.con.name}, pluck="name")
		frappe.db.set_value("Tally Check", name, "creation", add_days(now_datetime(), -40))
		check.start_daily()
		(new,) = frappe.get_all("Tally Check", filters={"connection": self.con.name}, pluck="name")
		self.assertNotEqual(name, new)

	def test_daily_comparison_fails(self):
		self.con.update({"compare_daily": 1}).save()
		for expected in (1, 0):  # told once, not every day
			check.start_daily()
			with patch.object(check, "enqueue_create_notification") as tell:
				check.take_slice(self.con.name, check.next_slice(self.con.name) | {"error": "Tally said no"})
			self.assertEqual(tell.call_count, expected)

	def test_files(self):
		self.con.way = "File"
		self.con.save()
		first, second = self.invoice(rate=100), self.invoice(rate=55)
		self.import_file(page.make_file(self.con.name))
		self.assert_same_books()
		self.assertRaises(frappe.ValidationError, page.make_file, self.con.name)
		second.cancel()
		third = self.invoice(rate=5)
		self.tally.companies[IN_TALLY]["ledgers"] = dict(self.tally.companies[IN_TALLY]["ledgers"])
		with patch.object(FakeTally, "load_ledger", lambda *args: "ALTERED"):  # "ignore existing ones"
			self.import_file(page.make_file(self.con.name))
		self.assert_same_books()
		self.assertEqual({v["number"] for v in self.tally.live()}, {first.name, third.name})

	# ---------------------------------------------------------- names

	def test_two_with_the_same_name_get_two_ledgers(self):
		ledgers = Ledgers(self.con.name, COMPANY)
		names = {"cash"}
		self.assertEqual(ledgers.get(self.cash).ledger_name, "Cash")
		for number in range(2):
			customer = frappe.get_doc(
				{
					"doctype": "Customer",
					"customer_name": "CASH",
					"customer_group": frappe.db.get_value("Customer Group", {"is_group": 0}),
					"territory": frappe.db.get_value("Territory", {"is_group": 0}),
				}
			).insert()
			name = ledgers.get(self.receivable, "Customer", customer.name).ledger_name
			self.assertNotIn(name.casefold(), names, number)
			names.add(name.casefold())

	def test_names_and_groups(self):
		self.assertEqual(clean_name(" Ada\n  Tea\x04 "), "Ada Tea")
		for root, kind, path, group in (
			("Asset", "Bank", ["HDFC"], "Bank Accounts"),
			("Asset", None, ["Deposit", "Current Assets"], "Deposits (Asset)"),
			("Asset", "Stock", ["Stores"], "Current Assets"),
			("Income", None, ["Sales", "Direct Income", "Income"], "Sales Accounts"),
			("Income", None, ["Interest", "Indirect Income", "Income"], "Indirect Incomes"),
			("Expense", None, ["Rent", "Indirect Expenses"], "Indirect Expenses"),
			("Liability", None, ["ICICI", "Unsecured Loans", "Loans"], "Unsecured Loans"),
			("Liability", None, ["Something"], "Current Liabilities"),
			("Equity", None, ["Owner"], "Capital Account"),
		):
			self.assertEqual(suggest_group(root, kind, path), group, path)

	def test_prepare(self):
		self.invoice()
		self.assertGreaterEqual(page.prepare_ledgers(self.con.name), 2)

	# ---------------------------------------------------------- rules and rights

	def test_start_has_to_be_the_first_day_of_a_year(self):
		self.con.start_date = add_days(self.start, 3)
		self.assertRaises(frappe.ValidationError, self.con.save)

	def test_start_stays_once_something_is_in_tally(self):
		self.invoice()
		self.sync()
		self.con.reload()
		self.con.start_date = add_days(self.start, -365)
		self.assertRaises(frappe.ValidationError, self.con.save)

	def test_ordinary_users_are_kept_out(self):
		user = ensure("User", "lr-nobody@example.com", email="lr-nobody@example.com", first_name="Nobody", send_welcome_email=0)  # fmt: skip
		# Frappe 15 does not look at roles while testing.
		with self.set_user(user), patch.dict(frappe.local.flags, {"in_test": False}):
			for call in (page.make_package, page.get_status, page.prepare_ledgers, page.look_now, page.make_file, page.get_ledger_choices):  # fmt: skip
				self.assertRaises(frappe.PermissionError, call, self.con.name)
			self.assertRaises(frappe.PermissionError, sync.send_again, [])
			self.assertRaises(frappe.PermissionError, sync.mark_gone, [])

	def test_package(self):
		old = self.con.get_password("api_secret")
		with zipfile.ZipFile(io.BytesIO(base64.b64decode(page.make_package(self.con.name)["content"]))) as z:
			config = json.loads(z.read("ledger-relay/config.json"))
			self.assertIn(b"class Agent", z.read("ledger-relay/agent.py"))
		self.con.reload()
		self.assertEqual(config["api_secret"], self.con.get_password("api_secret"))
		self.assertNotEqual(config["api_secret"], old)

	def test_status(self):
		self.invoice()
		self.sync()
		status = page.get_status(self.con.name)
		self.assertTrue(status["online"])
		self.assertEqual(status["counts"], {"In Tally": 1})

	def test_deleting_the_connection_cleans_up(self):
		self.invoice()
		self.sync()
		self.compare()
		self.con.reload().delete()
		for doctype in ("Tally Voucher", "Tally Ledger", "Tally Check"):
			self.assertEqual(frappe.db.count(doctype, {"connection": COMPANY}), 0)

	def test_stale_and_foreign_answers_are_ignored(self):
		doc = self.invoice()
		sync.scan(self.con.name)
		(step,) = sync.get_work(self.con.name, "one")
		good = {"id": step["id"], "attempt": step["attempt"], "status": "done", "fingerprint": step["fingerprint"], "date": step["date"], "type": step["type"], "master_id": "9"}  # fmt: skip
		sync.apply_result(self.con.name, "two", good)
		sync.apply_result(self.con.name, "one", good | {"attempt": 7})
		sync.apply_result("Another", "one", good)
		sync.apply_result(self.con.name, "one", {"id": {"a": 1}})
		self.assertEqual(self.record(doc).status, "Sending")
		sync.apply_result(self.con.name, "one", good)
		self.assertEqual((self.record(doc).status, self.record(doc).master_id), ("In Tally", "9"))

	def test_slices(self):
		self.con.sending = 0
		doc = frappe.get_doc({"doctype": "Tally Check", "connection": self.con.name, "from_date": self.start, "to_date": self.start}).insert()  # fmt: skip
		piece = check.next_slice(self.con.name)
		self.assertEqual((piece["from"], piece["to"]), (str(self.start), str(self.start)))
		check.take_slice(self.con.name, piece | {"error": "Tally said no"})
		self.assertEqual((doc.reload() or doc).status, "Failed")
		self.assertIsNone(check.next_slice(self.con.name))
