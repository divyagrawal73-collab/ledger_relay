import frappe
from frappe import _
from frappe.model.document import Document

from ledger_relay.ledgers import clean_name


class TallyLedger(Document):
	def validate(self) -> None:
		self.ledger_name = clean_name(self.ledger_name)
		self.ledger_group = clean_name(self.ledger_group)
		if not self.ledger_name or not self.ledger_group:
			frappe.throw(_("Give both a ledger and a group"))
		same = {
			"connection": self.connection,
			"source_type": self.source_type,
			"source_name": self.source_name,
			"name": ["!=", self.name],
		}
		if frappe.db.exists("Tally Ledger", same):
			frappe.throw(_("{0} has a ledger already").format(self.source_name))
