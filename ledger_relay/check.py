"""Compares the vouchers in Tally with the ones Ledger Relay has put there.

The agent reads the vouchers in Tally in slices of a few days and sends what it found.
Each slice is compared at once, so nothing of Tally is kept in ERPNext except differences."""

import json
import re

import frappe
from frappe import _
from frappe.desk.doctype.notification_log.notification_log import enqueue_create_notification
from frappe.utils import add_days, flt, getdate
from frappe.utils.user import get_users_with_role

SLICE = 7  # days
MAX_ROWS = 2000
DAILY = 31  # days a daily comparison looks back, and days it is kept
MARK = re.compile(r"\[ERPNext (.+?) ([0-9a-f]{8})\]\s*$")


def start_daily() -> None:
	"""Ask for a comparison of the last days. The agent does it when Tally is open the next time."""
	for con in frappe.get_all(
		"Tally Connection",
		filters={"enabled": 1, "sending": 1, "compare_daily": 1, "way": "Agent"},
		fields=["name", "start_date"],
	):
		ours = {"connection": con.name, "automatic": 1}
		for name in frappe.get_all(
			"Tally Check", filters={**ours, "creation": ["<", add_days(getdate(), -DAILY)]}, pluck="name"
		):
			frappe.delete_doc("Tally Check", name, ignore_permissions=True)
		until = add_days(getdate(), -1)
		since = max(getdate(add_days(until, 1 - DAILY)), getdate(con.start_date))
		if since > getdate(until) or frappe.db.exists("Tally Check", {**ours, "status": "Waiting"}):
			continue  # nothing yet, or the computer with Tally was off since the last one
		frappe.get_doc({"doctype": "Tally Check", **ours, "from_date": since, "to_date": until}).insert(
			ignore_permissions=True
		)


def next_slice(connection: str) -> dict | None:
	check = frappe.db.get_value(
		"Tally Check",
		{"connection": connection, "status": "Waiting"},
		["name", "from_date", "to_date", "done_until"],
		as_dict=True,
		order_by="creation asc",
	)
	if not check:
		return None
	start = add_days(check.done_until, 1) if check.done_until else check.from_date
	end = min(getdate(add_days(start, SLICE - 1)), getdate(check.to_date))
	return {"check": check.name, "from": str(start), "to": str(end)}


def take_slice(connection: str, answer: dict) -> None:
	expected = next_slice(connection)
	if not expected or any(answer.get(k) != expected[k] for k in expected):
		return  # a repeated answer
	doc = frappe.get_doc("Tally Check", expected["check"], for_update=True)
	if answer.get("error"):
		doc.update({"status": "Failed", "message": str(answer["error"])[:500]})
		doc.save(ignore_permissions=True)
		tell(doc)
		return
	compare(doc, expected["from"], expected["to"], answer.get("vouchers") or [])
	doc.done_until = expected["to"]
	if getdate(doc.done_until) >= getdate(doc.to_date) or len(doc.rows) >= MAX_ROWS:
		finish(doc)
	doc.different = len(doc.rows)
	doc.save(ignore_permissions=True)
	if doc.status == "Finished":
		tell(doc)


def compare(doc, start: str, end: str, found: list[dict]) -> None:
	ours = frappe.get_all(
		"Tally Voucher",
		filters={"connection": doc.connection, "present": ["!=", ""], "sent_date": ["between", [start, end]]},
		fields=["name", "reference_doctype", "reference_name", "present", "master_id", "sent_date"],
	)
	missing = {row.name: row for row in ours}
	for item in found:
		record = find_record(doc.connection, item)
		if record:
			missing.pop(record.name, None)
		if item.get("cancelled"):
			if record and record.present:
				add(doc, "Cancelled in Tally", item, record, _("Cancelled in Tally, but not in ERPNext"))
			continue
		if not record or not record.present:
			add(doc, "Only in Tally", item, record, describe(item.get("lines") or []))
			continue
		notes = differences(record, item)
		if notes:
			add(doc, "Changed in Tally", item, record, "\n".join(notes))
		else:
			doc.equal = (doc.equal or 0) + 1
	for row in missing.values():
		add(doc, "Not in Tally", {"date": row.sent_date}, row, _("It was sent, but it is not there any more"))
	for row in frappe.get_all(
		"Tally Voucher",
		filters={
			"connection": doc.connection,
			"present": ["in", ["", None]],
			"wanted": ["!=", ""],
			"posting_date": ["between", [start, end]],
		},
		fields=["name", "reference_doctype", "reference_name", "posting_date", "status", "message"],
	):
		note = f"{_(row.status)}: {row.message}" if row.message else _(row.status)
		add(doc, "Not sent yet", {"date": row.posting_date}, row, note)


def find_record(connection: str, item: dict) -> dict | None:
	"""By the mark in the narration, and if somebody removed that, by the number inside Tally."""
	fields = ["name", "reference_doctype", "reference_name", "present", "sent_date", "content", "wanted"]
	mark = MARK.search(item.get("narration") or "")
	if mark:
		for row in frappe.get_all(
			"Tally Voucher", filters={"connection": connection, "reference_name": mark[1]}, fields=fields
		):
			if (row.present or "").startswith(mark[2]):
				return row
		return None  # an older version, or one of another site
	if not item.get("master_id"):
		return None
	return frappe.db.get_value(
		"Tally Voucher", {"connection": connection, "master_id": item["master_id"]}, fields, as_dict=True
	)


def differences(record: dict, item: dict) -> list[str]:
	notes = []
	if getdate(item.get("date")) != getdate(record.sent_date):
		notes.append(_("Date {0} instead of {1}").format(item.get("date"), record.sent_date))
	if record.present != record.wanted:
		return notes  # it is about to be replaced, and what was sent is not kept
	ours, theirs = {}, {}
	for amounts, lines in ((ours, json.loads(record.content)["lines"]), (theirs, item.get("lines") or [])):
		for line in lines:
			name = str(line["ledger"]).casefold()
			old = amounts.get(name, (line["ledger"], 0))
			amounts[name] = (old[0], flt(old[1] + flt(line["amount"]), 2))
	for name in {**ours, **theirs}:
		title = (ours.get(name) or theirs[name])[0]
		a, b = ours.get(name, (title, 0))[1], theirs.get(name, (title, 0))[1]
		if abs(a - b) > 0.004:
			notes.append(_("{0}: {1} in Tally, {2} in ERPNext").format(title, side(b), side(a)))
	return notes


def side(amount: float) -> str:
	return f"{abs(amount):,.2f} {_('Dr') if amount > 0 else _('Cr')}" if amount else "0"


def describe(lines: list[dict]) -> str:
	return ", ".join(f"{line['ledger']} {side(flt(line['amount']))}" for line in lines[:6])


def add(doc, kind: str, item: dict, record: dict | None, note: str) -> None:
	if len(doc.rows) >= MAX_ROWS:
		return
	doc.append(
		"rows",
		{
			"kind": kind,
			"date": getdate(item.get("date")),
			"reference_doctype": record and record.reference_doctype,
			"reference_name": record and record.reference_name,
			"tally_number": " ".join(str(item.get(k) or "") for k in ("type", "number")).strip()[:140],
			"note": note[:1000],
		},
	)


def finish(doc) -> None:
	"""A voucher that was moved to another day turned up twice: missing here, changed there."""
	moved = {row.reference_name for row in doc.rows if row.kind in ("Changed in Tally", "Cancelled in Tally")}
	doc.rows = [row for row in doc.rows if not (row.kind == "Not in Tally" and row.reference_name in moved)]
	for number, row in enumerate(doc.rows, 1):
		row.idx = number
	doc.status = "Finished"
	doc.message = (
		_("Only the first {0} differences are shown").format(MAX_ROWS) if len(doc.rows) >= MAX_ROWS else ""
	)


def tell(doc) -> None:
	"""Notify about a daily comparison, but only of what the one before did not show yet."""
	if not doc.automatic:
		return
	if doc.status == "Failed":
		before = last_daily(doc, ["Finished", "Failed"])
		if before and before.status == "Failed":
			return
		subject = _("The comparison with Tally failed for {0}").format(doc.connection)
	else:
		before = last_daily(doc, ["Finished"])  # one that failed did not see everything
		new = len(in_tally(doc) - (in_tally(before) if before else set()))
		if not new:
			return
		subject = _("New differences between ERPNext and Tally for {0}: {1}").format(doc.connection, new)
	con = frappe.get_doc("Tally Connection", doc.connection)
	users = [
		user
		for user in get_users_with_role("Accounts Manager")
		if frappe.has_permission("Tally Connection", "read", doc=con, user=user)
	]
	if users:
		enqueue_create_notification(
			users,
			{
				"type": "Alert",
				"document_type": doc.doctype,
				"document_name": doc.name,
				"subject": frappe.utils.escape_html(subject),
				"from_user": frappe.session.user,
			},
		)


def last_daily(doc, states: list[str]):
	names = frappe.get_all(
		"Tally Check",
		filters={
			"connection": doc.connection,
			"automatic": 1,
			"status": ["in", states],
			"name": ["!=", doc.name],
		},
		pluck="name",
		order_by="creation desc",
		limit=1,
	)
	return frappe.get_doc("Tally Check", names[0]) if names else None


def in_tally(doc) -> set[tuple]:
	"""What somebody has to look at. A voucher that waits to be sent settles itself, or shows as failed."""
	return {
		(row.kind, str(row.date), row.reference_name or "", row.tally_number or "", row.note)
		for row in doc.rows
		if row.kind != "Not sent yet"
	}
