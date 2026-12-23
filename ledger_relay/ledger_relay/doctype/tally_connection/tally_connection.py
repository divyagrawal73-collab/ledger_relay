import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import getdate

from ledger_relay.install import create_agent_user

TYPES = ("sales", "purchase", "credit_note", "debit_note", "receipt", "payment", "contra", "journal")


class TallyConnection(Document):
	def before_insert(self) -> None:
		self.user = create_agent_user()
		self.set_new_key()

	def validate(self) -> None:
		self.tally_company = self.tally_company.strip()
		for name in TYPES:
			self.set(f"{name}_type", self.get(f"{name}_type").strip())
		old = self.get_doc_before_save()
		if not old or getdate(old.start_date) != getdate(self.start_date):
			self.check_start()
		if old and getdate(old.start_date) != getdate(self.start_date):
			self.scanned_until = None

	def check_start(self) -> None:
		"""In the middle of a year Tally would be missing the income and expenses so far."""
		first_days = frappe.get_all("Fiscal Year", pluck="year_start_date")
		if getdate(self.start_date) not in first_days:
			frappe.throw(_("Start with the first day of a financial year"))
		if self.name and frappe.db.exists("Tally Voucher", {"connection": self.name, "present": ["!=", ""]}):
			frappe.throw(_("Vouchers are in Tally already. The first day can no longer change."))

	def on_update(self) -> None:
		if self.has_value_changed("sending") and self.sending and self.enabled:
			frappe.enqueue(
				"ledger_relay.sync.scan",
				connection=self.name,
				queue="long",
				timeout=3600,
				enqueue_after_commit=True,
			)

	def set_new_key(self) -> tuple[str, str]:
		"""Replace the key. An agent that still has the old one is shut out."""
		self.api_key = frappe.generate_hash(length=24)
		self.api_secret = frappe.generate_hash(length=40)
		return self.api_key, self.api_secret

	def on_trash(self) -> None:
		for check in frappe.get_all("Tally Check", filters={"connection": self.name}, pluck="name"):
			frappe.delete_doc("Tally Check", check, ignore_permissions=True)
		for doctype in ("Tally Voucher", "Tally Ledger"):
			frappe.db.delete(doctype, {"connection": self.name})
