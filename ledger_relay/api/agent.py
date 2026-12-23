"""What the agent next to Tally may ask for. See public/agent/agent.py.

Agents sign in with the key of their Tally Connection through Frappe's own
"Frappe-Authorization-Source" mechanism. They run as a user without any role.
"""

import hmac
import json

import frappe
from frappe import _
from frappe.utils import add_to_date, get_datetime, now_datetime
from frappe.utils.password import get_decrypted_password

from ledger_relay import check, sync
from ledger_relay.install import AGENT_USER

IDLE = 30  # seconds between two questions when there is nothing to do
DOORS = ("/api/method/ledger_relay.api.agent.poll",)


def guard() -> None:
	"""Runs after every sign-in. The key of a connection opens the door below and no other.

	A user without any role is not harmless by itself: everybody who has signed in
	may upload files, for example. Frappe looks at "cmd" before it looks at the path."""
	if frappe.session.user == AGENT_USER and (
		frappe.request.path not in DOORS or frappe.form_dict.get("cmd")
	):
		raise frappe.PermissionError


@frappe.whitelist(methods=["POST"])
def poll(
	instance: str,
	results: list | None = None,
	found: dict | None = None,
	state: str | None = None,
	ready: bool | int = False,
	ledgers: list | None = None,
	openings_done: bool | int = False,
	version: str | None = None,
	platform: str | None = None,
) -> dict:
	"""Hand in what was done and get the next steps.

	An answer that gets lost on the way does no harm: the steps are handed out again, with
	the request to look into Tally first."""
	con = get_connection()
	for result in (results or [])[:200]:
		if isinstance(result, dict):
			sync.apply_result(con.name, instance, result)
	if isinstance(found, dict):
		check.take_slice(con.name, found)
	if openings_done and not con.openings_done:
		con.db_set("openings_done", 1, update_modified=False)
	remember(con, state, ledgers, version, platform)

	answer = {"company": con.tally_company, "work": [], "read": None, "openings": None, "ask_in": IDLE}
	if not ready or con.way != "Agent":
		return answer
	answer["read"] = check.next_slice(con.name)
	if con.sending and con.send_openings and not con.openings_done:
		answer["openings"] = sync.get_opening_ledgers(con)
	elif con.sending:
		answer["work"] = sync.get_work(con.name, instance)
	if answer["work"] or answer["read"] or answer["openings"] is not None:
		answer["ask_in"] = 0
	return answer


def get_connection() -> dict:
	"""The connection whose key signed this request.

	Frappe has checked the key already, but it accepts other ways to sign in too,
	so check here that it really was the key and secret of this connection."""
	kind, _sep, token = (frappe.get_request_header("Authorization") or "").partition(" ")
	api_key, _sep, api_secret = token.partition(":")
	if (
		kind.lower() == "token"
		and api_key
		and api_secret
		and frappe.get_request_header("Frappe-Authorization-Source") == "Tally Connection"
	):
		name = frappe.db.get_value("Tally Connection", {"api_key": api_key})
		if name:
			secret = get_decrypted_password("Tally Connection", name, "api_secret", raise_exception=False)
			if secret and hmac.compare_digest(secret.encode(), api_secret.encode()):
				return frappe.get_doc("Tally Connection", name)
	frappe.throw(_("This is not the key of a Tally connection"), frappe.PermissionError)


def remember(con, state: str | None, ledgers: list | None, version: str | None, platform: str | None) -> None:
	"""Note that the agent is alive, but write at most every 45 seconds unless something changed."""
	values = {}
	if state is not None:
		values["tally_state"] = state[:500]
	if version is not None:
		values["agent_version"] = version[:20]
	if platform is not None:
		values["platform"] = platform[:100]
	if ledgers is not None:
		values["ledgers_in_tally"] = json.dumps([str(name)[:140] for name in ledgers[:50000]])
	now = now_datetime()
	recent = con.last_contact and get_datetime(con.last_contact) > add_to_date(now, seconds=-45)
	if recent and all((con.get(k) or "") == v for k, v in values.items()):
		return
	frappe.db.set_value("Tally Connection", con.name, {**values, "last_contact": now}, update_modified=False)
