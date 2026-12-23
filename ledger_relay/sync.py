"""Keeps the list of vouchers up to date, and decides what has to be done in Tally.

Every document with ledger entries has one Tally Voucher record. It holds two facts:

    wanted   the fingerprint of the voucher as ERPNext has it now, empty if it is cancelled
    present  the fingerprint of the voucher that is in Tally, empty if there is none

If they are equal there is nothing to do. If something is present that is not wanted it is
cancelled, and if something is wanted that is not present it is created. A changed voucher
goes through both, so Tally keeps a trace of it. There are no other steps."""

import json

import frappe
from frappe import _
from frappe.utils import add_to_date, cint, getdate, now_datetime, strip_html

from ledger_relay import tally_xml
from ledger_relay.ledgers import Ledgers, openings
from ledger_relay.vouchers import LEFT_OUT, build, fingerprint

OVERLAP = 15  # minutes; an entry may be saved some time after the moment it carries
BATCH = 25
LEASE = 5  # minutes an agent has before somebody else may take its work


# ---------------------------------------------------------------- finding what changed


def scan_all() -> None:
	for name in frappe.get_all("Tally Connection", filters={"enabled": 1, "sending": 1}, pluck="name"):
		scan_later(name)


def scan_later(connection: str) -> None:
	"""One at a time for each connection. The first one may take long in a company with many years."""
	frappe.enqueue(
		"ledger_relay.sync.scan",
		connection=connection,
		queue="long",
		timeout=3 * 60 * 60,
		job_id=f"ledger-relay-{connection}",
		deduplicate=True,
		enqueue_after_commit=True,
	)


def scan(connection: str, everything: bool = False) -> int:
	"""Look at every document whose ledger entries changed since the last time."""
	con = frappe.get_doc("Tally Connection", connection)
	started = now_datetime()
	entry = frappe.qb.DocType("GL Entry")
	query = (
		frappe.qb.from_(entry)
		.select(entry.voucher_type, entry.voucher_no)
		.distinct()
		.where((entry.company == con.company) & (entry.posting_date >= con.start_date))
		.where(entry.voucher_type.notin(LEFT_OUT))
	)
	if con.scanned_until and not everything:
		query = query.where(entry.modified >= add_to_date(con.scanned_until, minutes=-OVERLAP))
	documents = set(query.run())
	if not everything:
		# Books that are open again, and documents whose entries were all removed.
		documents |= {
			(row.reference_doctype, row.reference_name)
			for row in frappe.get_all(
				"Tally Voucher",
				filters={"connection": con.name, "status": "Held"},
				fields=["reference_doctype", "reference_name"],
			)
		}
	ledgers = Ledgers(con.name, con.company)
	for number, (doctype, name) in enumerate(sorted(documents), 1):
		try_refresh(con, ledgers, doctype, name)
		if number % 200 == 0 and not frappe.flags.in_test:
			# A long first run must not be lost, and each record stands alone.
			frappe.db.commit()  # nosemgrep
	frappe.db.set_value(con.doctype, con.name, "scanned_until", started, update_modified=False)
	return len(documents)


def try_refresh(con, ledgers: Ledgers, doctype: str, name: str, force: bool = False) -> None:
	"""One broken document must not keep all the others from Tally."""
	frappe.db.savepoint("ledger_relay")
	try:
		refresh(con, ledgers, doctype, name, force)
	except Exception as e:
		frappe.db.rollback(save_point="ledger_relay")
		ledgers.read()  # it may hold ledgers that were just taken back
		frappe.log_error(f"Ledger Relay could not read {doctype} {name}"[:140])
		note_problem(con, doctype, name, str(e))


def note_problem(con, doctype: str, name: str, problem: str) -> None:
	key = {"connection": con.name, "reference_doctype": doctype, "reference_name": name}
	values = {"status": "Failed", "message": _("Could not be read: {0}").format(strip_html(problem))[:500]}
	record = frappe.db.get_value("Tally Voucher", key, ["name", "status"], as_dict=True)
	if not record:
		add_record({**key, **values})
	elif record.status != "Sending":
		frappe.db.set_value("Tally Voucher", record.name, values, update_modified=False)


def add_record(values: dict) -> None:
	doc = frappe.get_doc({"doctype": "Tally Voucher", **values})
	doc.flags.ignore_links = True  # entries can outlive their document
	doc.insert(ignore_permissions=True)


def refresh(con, ledgers: Ledgers, doctype: str, name: str, force: bool = False) -> None:
	"""Bring the record of one document up to date."""
	voucher = build(con, ledgers, doctype, name)
	wanted = fingerprint(voucher)
	record = frappe.db.get_value(
		"Tally Voucher",
		{"connection": con.name, "reference_doctype": doctype, "reference_name": name},
		["name", "wanted", "present", "status", "posting_date", "sent_date", "open_attempt"],
		as_dict=True,
		for_update=True,
	)
	if not record and not voucher:
		return
	values = {"wanted": wanted}
	if voucher:
		values |= {
			"posting_date": voucher["date"],
			"voucher_type": voucher["type"],
			"amount": sum(line["amount"] for line in voucher["lines"] if line["amount"] > 0),
			"currency": frappe.get_cached_value("Company", con.company, "default_currency"),
			"content": json.dumps(voucher),
		}
	if record and record.wanted == wanted and record.status != "Held" and not force:
		return
	old = record or frappe._dict(present="", sent_date=None, open_attempt=0, status="")
	if old.status != "Sending":  # the agent has it now; what is left to do shows when it answers
		values |= next_status(con, old, wanted, voucher)
	if record:
		frappe.db.set_value("Tally Voucher", record.name, values, update_modified=False)
	else:
		add_record({"connection": con.name, "reference_doctype": doctype, "reference_name": name, **values})


def next_status(con, record: dict, wanted: str, voucher: dict | None) -> dict:
	if wanted == (record.present or "") and not record.open_attempt:
		return {"status": "In Tally" if wanted else "Cancelled", "message": ""}
	if voucher and voucher["difference"]:
		message = _("Debit and credit differ by {0} in ERPNext").format(voucher["difference"])
		return {"status": "Failed", "message": message}
	dates = [getdate(d) for d in (voucher and voucher["date"], record.sent_date) if d]
	if con.locked_until and dates and min(dates) <= getdate(con.locked_until):
		return {"status": "Held", "message": _("The books are closed until {0}").format(con.locked_until)}
	return {"status": "Waiting", "message": ""}


# ---------------------------------------------------------------- handing out work


def get_work(connection: str, instance: str) -> list[dict]:
	"""The next steps for the agent. A step stays with its agent until the agent has answered."""
	con = frappe.get_cached_doc("Tally Connection", connection)
	now = now_datetime()
	rows = frappe.get_all(
		"Tally Voucher",
		filters={"connection": connection, "status": ["in", ["Waiting", "Sending"]]},
		fields=["name", "status", "instance", "handed_out"],
		order_by="posting_date asc, creation asc, name asc",
		limit=BATCH * 4,
	)
	work = []
	for row in rows:
		busy = row.status == "Sending" and row.instance != instance
		if busy and row.handed_out and row.handed_out > add_to_date(now, minutes=-LEASE):
			continue
		doc = frappe.get_doc("Tally Voucher", row.name, for_update=True)
		if doc.status not in ("Waiting", "Sending"):
			continue
		step = make_step(con, doc)
		doc.db_set(
			{
				"status": "Sending",
				"instance": instance[:64],
				"handed_out": now,
				"attempt": step["attempt"],
				"open_attempt": 1,
			},
			update_modified=False,
		)
		work.append(step)
		if len(work) == BATCH:
			break
	return work


def make_step(con, doc) -> dict:
	"""One step as the agent wants it. "look" says that an earlier attempt has no answer, so
	that the voucher may be in Tally already and the agent has to look there first."""
	step = {"id": doc.name, "attempt": cint(doc.attempt) + 1, "look": bool(doc.open_attempt)}
	if doc.present:
		mark = tally_xml.marker(doc.reference_name, doc.present)
		return step | {
			"do": "cancel",
			"date": str(doc.sent_date),
			"master_id": doc.master_id or "",
			"mark": mark,
			"type": doc.sent_type,
			"fingerprint": doc.present,
			"reason": _("Changed or cancelled in ERPNext") + " " + mark,
		}
	voucher = json.loads(doc.content)
	return step | {
		"do": "create",
		"date": voucher["date"],
		"mark": tally_xml.marker(doc.reference_name, doc.wanted),
		"type": voucher["type"],
		"fingerprint": doc.wanted,
		"xml": tally_xml.envelope(con.tally_company, "Vouchers", [tally_xml.voucher(voucher, doc.wanted)]),
		"ledgers": {
			name: tally_xml.envelope(con.tally_company, "All Masters", [tally_xml.ledger(name, group)])
			for name, group in voucher["groups"].items()
		},
	}


def get_opening_ledgers(con) -> dict[str, dict]:
	"""The ledgers that start with a balance. They are made once, before the first voucher."""
	return {
		name: {
			"create": tally_xml.envelope(
				con.tally_company, "All Masters", [tally_xml.ledger(name, item["group"], item["balance"])]
			),
			"alter": tally_xml.envelope(
				con.tally_company, "All Masters", [tally_xml.opening(name, item["balance"])]
			),
		}
		for name, item in openings(con.name).items()
	}


# ---------------------------------------------------------------- taking results


def apply_result(connection: str, instance: str, result: dict) -> None:
	"""What the agent says about one step: done, failed, or not tried."""
	name = str(result.get("id") or "")
	if not frappe.db.exists("Tally Voucher", {"name": name, "connection": connection}):
		return
	doc = frappe.get_doc("Tally Voucher", name, for_update=True)
	if doc.status != "Sending" or doc.instance != instance or cint(result.get("attempt")) != doc.attempt:
		return  # an answer that was given before, or to a question that is no longer open
	con = frappe.get_cached_doc("Tally Connection", connection)
	outcome = result.get("status")
	values = {"message": str(result.get("message") or "")[:500]}
	if outcome == "done":
		values["open_attempt"] = 0
		if doc.present:
			values |= {"present": "", "master_id": "", "sent_type": "", "sent_date": None}
		else:
			values |= {
				"present": str(result.get("fingerprint") or "")[:16],
				"master_id": str(result.get("master_id") or "")[:20],
				"sent_type": str(result.get("type") or "")[:140],
				"sent_date": getdate(result.get("date")),
				"sent_on": now_datetime(),
			}
	elif outcome == "failed":
		values |= {"open_attempt": 0, "status": "Failed"}
	elif outcome == "not tried":
		# Whatever was unknown before this attempt still is.
		values |= {"open_attempt": cint(bool(result.get("look")))}
	else:
		values |= {"status": "Waiting"}  # unknown: look again next time
	doc.update(values)
	if "status" not in values:
		voucher = json.loads(doc.content) if doc.wanted else None
		state = next_status(con, doc, doc.wanted or "", voucher)
		if outcome == "not tried" and state["status"] == "Waiting":
			state["message"] = values["message"]
		values |= state
	doc.db_set(values, update_modified=False)


@frappe.whitelist(methods=["POST"])
def send_again(names: list | str) -> int:
	"""Try failed vouchers again, with the ledger names as they are now."""
	frappe.only_for(("System Manager", "Accounts Manager"))
	names = frappe.parse_json(names) if isinstance(names, str) else names
	count = 0
	for name in names[:500]:
		doc = frappe.get_doc("Tally Voucher", name, for_update=True)
		doc.check_permission("read")
		if doc.status != "Failed":
			continue
		con = frappe.get_doc("Tally Connection", doc.connection)
		try_refresh(
			con, Ledgers(con.name, con.company), doc.reference_doctype, doc.reference_name, force=True
		)
		count += 1
	return count


@frappe.whitelist(methods=["POST"])
def mark_gone(names: list | str) -> int:
	"""Somebody deleted these vouchers in Tally, or never imported the file. What ERPNext
	still has is sent again. The agent looks first, so a voucher that is there stays single."""
	frappe.only_for(("System Manager", "Accounts Manager"))
	names = frappe.parse_json(names) if isinstance(names, str) else names
	count = 0
	for name in names[:500]:
		doc = frappe.get_doc("Tally Voucher", name, for_update=True)
		doc.check_permission("read")
		if doc.status not in ("Failed", "In Tally") or not doc.present:
			continue
		values = {"present": "", "master_id": "", "sent_type": "", "sent_date": None}
		values["open_attempt"] = cint(bool(doc.wanted))
		doc.update(values)
		con = frappe.get_doc("Tally Connection", doc.connection)
		voucher = json.loads(doc.content) if doc.wanted else None
		doc.db_set({**values, **next_status(con, doc, doc.wanted or "", voucher)}, update_modified=False)
		count += 1
	return count
