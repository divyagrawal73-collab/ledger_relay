import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import date_diff, getdate


class TallyCheck(Document):
	def validate(self) -> None:
		if getdate(self.from_date) > getdate(self.to_date):
			frappe.throw(_("The first day comes after the last one"))
		if date_diff(self.to_date, self.from_date) > 366:
			frappe.throw(_("Choose a year at most"))

	def before_insert(self) -> None:
		con = frappe.get_doc("Tally Connection", self.connection)
		con.check_permission("read")
		if con.way != "Agent":
			frappe.throw(_("Only the agent can read the vouchers in Tally"))
