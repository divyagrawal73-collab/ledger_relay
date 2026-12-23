"""What people do on the Tally Connection page."""

import base64
import io
import json
import zipfile

import frappe
from frappe import _
from frappe.utils import add_to_date, cint, get_datetime, get_url, now_datetime

from ledger_relay import sync, tally_xml
from ledger_relay.ledgers import make_all

ONLINE_FOR = 120  # seconds
MANAGERS = ("System Manager", "Accounts Manager")

README = """LEDGER RELAY - {company}

This folder connects TallyPrime on this computer to
{site}

Keep config.json to yourself. It holds the key of this connection.

1. In TallyPrime press F1 (Help) > Settings > Connectivity and let TallyPrime act as
   "Both" (or "Server") on port 9000. Open the company "{tally_company}".
2. Unpack this zip file into a folder of its own.
3. Install Python 3.8 or newer if it is missing (python.org).
4. Start the agent in that folder:   python agent.py
5. Open the Tally Connection page in {site}
   It shows within a minute whether Tally answers.

Vouchers are sent only while "Send vouchers" is ticked there.
Another port or computer: add "tally": "192.168.1.20:9000" to config.json.
The agent writes what it does to agent.log in the same folder.
"""

FILE_README = """LEDGER RELAY - {company}

Back up the company in Tally first. Then import the files in this order:

1. 1-ledgers.xml    Import > Masters. {existing}
2. 2-vouchers.xml   Import > Transactions.

{count} step(s), made on {now}. Import each file once. A later download holds only what is
new or changed since this one.

Voucher types must use manual numbering in Tally, because a changed or cancelled voucher
is found by its number.
"""


def get_own(connection: str, permission: str = "write"):
	doc = frappe.get_doc("Tally Connection", connection)
	doc.check_permission(permission)
	return doc


@frappe.whitelist(methods=["POST"])
def make_package(connection: str) -> dict:
	"""Give the connection a new key and return the agent together with that key.

	The key exists in readable form only in this file. Making another package
	replaces the key, which also shuts out an agent on a lost computer."""
	frappe.only_for("System Manager")
	doc = get_own(connection)
	api_key, api_secret = doc.set_new_key()
	doc.save()
	site = get_url()
	# A fixed file of this app.
	path = frappe.get_app_path("ledger_relay", "public", "agent", "agent.py")
	with open(path, encoding="utf-8") as f:  # nosemgrep
		agent = f.read()
	config = {"site": site, "api_key": api_key, "api_secret": api_secret, "tally": "127.0.0.1:9000"}
	readme = README.format(company=doc.company, tally_company=doc.tally_company, site=site)
	files = {
		"ledger-relay/agent.py": agent,
		"ledger-relay/config.json": json.dumps(config, indent=1),
		"ledger-relay/README.txt": readme.replace("\n", "\r\n"),
	}
	return pack(f"ledger-relay-{frappe.scrub(doc.name).replace('_', '-')}.zip", files)


def pack(filename: str, files: dict[str, str]) -> dict:
	package = io.BytesIO()
	with zipfile.ZipFile(package, "w", zipfile.ZIP_DEFLATED) as z:
		for name, content in files.items():
			z.writestr(name, content)
	return {"filename": filename, "content": base64.b64encode(package.getvalue()).decode()}


@frappe.whitelist()
def get_status(connection: str) -> dict:
	"""For the page, which refreshes itself while somebody sets up the computer."""
	doc = get_own(connection, "read")
	since = add_to_date(now_datetime(), seconds=-ONLINE_FOR)
	counts = dict(
		frappe.get_all(
			"Tally Voucher",
			filters={"connection": doc.name},
			fields=["status", {"COUNT": "name", "as": "number"}]
			if cint(frappe.__version__.split(".")[0]) >= 16
			else ["status", "count(name) as number"],
			group_by="status",
			as_list=True,
		)
	)
	return {
		"online": bool(doc.last_contact and get_datetime(doc.last_contact) > since),
		"last_contact": doc.last_contact,
		"tally_state": doc.tally_state,
		"platform": doc.platform,
		"agent_version": doc.agent_version,
		"counts": counts,
		"ledgers": frappe.db.count("Tally Ledger", {"connection": doc.name}),
	}


@frappe.whitelist(methods=["POST"])
def prepare_ledgers(connection: str) -> int:
	"""List every account and party that has entries, for people to check the names."""
	return make_all(get_own(connection).name)


@frappe.whitelist(methods=["POST"])
def look_now(connection: str) -> None:
	doc = get_own(connection)
	if not doc.sending:
		frappe.throw(_('Tick "Send vouchers" and save first'))
	frappe.enqueue(
		"ledger_relay.sync.scan",
		connection=doc.name,
		queue="long",
		job_id=f"ledger-relay-{doc.name}",
		deduplicate=True,
	)


@frappe.whitelist()
def get_ledger_choices(connection: str) -> list[str]:
	"""The ledgers Tally has, for the field in Tally Ledger."""
	return json.loads(get_own(connection, "read").ledgers_in_tally or "[]")


@frappe.whitelist(methods=["POST"])
def make_file(connection: str) -> dict:
	"""Everything that is waiting, as files to import by hand. It counts as sent from then on."""
	con = get_own(connection)
	if con.way != "File":
		frappe.throw(_("This connection uses the agent"))
	if not con.sending:
		frappe.throw(_('Tick "Send vouchers" and save first'))
	sync.scan(con.name)
	con.reload()
	masters, messages, steps = {}, [], 0
	with_openings = con.send_openings and not con.openings_done
	if with_openings:
		for name, item in sync.openings(con.name).items():
			masters[name] = tally_xml.ledger(name, item["group"], item["balance"])
		con.db_set("openings_done", 1, update_modified=False)
	names = frappe.get_all(
		"Tally Voucher",
		filters={"connection": con.name, "status": "Waiting"},
		pluck="name",
		order_by="posting_date asc, creation asc, name asc",
	)
	for name in names:
		doc = frappe.get_doc("Tally Voucher", name, for_update=True)
		values = {
			"present": "",
			"master_id": "",
			"sent_type": "",
			"sent_date": None,
			"sent_on": now_datetime(),
		}
		if doc.present:
			reason = _("Changed or cancelled in ERPNext")
			messages.append(
				tally_xml.cancel(doc.sent_type, doc.sent_date, "Voucher Number", doc.reference_name, reason)
			)
			steps += 1
		if doc.wanted:
			voucher = json.loads(doc.content)
			for ledger, group in voucher["groups"].items():
				masters.setdefault(ledger, tally_xml.ledger(ledger, group))
			messages.append(tally_xml.voucher(voucher, doc.wanted))
			values |= {"present": doc.wanted, "sent_type": voucher["type"], "sent_date": voucher["date"]}
			steps += 1
		values |= {"status": "In Tally" if doc.wanted else "Cancelled", "message": ""}
		doc.db_set(values, update_modified=False)
	if not steps and not masters:
		frappe.throw(_("There is nothing new to import"))
	readme = FILE_README.format(
		company=con.company,
		count=steps,
		now=now_datetime().strftime("%Y-%m-%d %H:%M"),
		existing="Ledgers that exist already: choose to change them, because this file has their opening balances."
		if with_openings
		else "Ledgers that exist already: choose to ignore them.",
	)
	stamp = now_datetime().strftime("%Y%m%d-%H%M")
	return pack(
		f"tally-{frappe.scrub(con.name).replace('_', '-')}-{stamp}.zip",
		{
			"1-ledgers.xml": tally_xml.envelope(con.tally_company, "All Masters", list(masters.values())),
			"2-vouchers.xml": tally_xml.envelope(con.tally_company, "Vouchers", messages),
			"README.txt": readme.replace("\n", "\r\n"),
		},
	)
