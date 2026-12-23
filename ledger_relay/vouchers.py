"""Turns the ledger entries of one ERPNext document into one voucher for Tally.

The amounts come from the General Ledger and not from the document, so the balances in
Tally end up equal to those in ERPNext whatever the document is."""

import hashlib
import json

import frappe
from frappe.utils import flt

from ledger_relay.ledgers import MONEY_GROUPS, Ledgers, clean_name

# Tally closes the profit and loss accounts by itself.
LEFT_OUT = ("Period Closing Voucher",)


def get_entries(company: str, voucher_type: str, voucher_no: str) -> list[dict]:
	return frappe.get_all(
		"GL Entry",
		filters={
			"company": company,
			"voucher_type": voucher_type,
			"voucher_no": voucher_no,
			"is_cancelled": 0,
		},
		fields=[
			"account",
			"party_type",
			"party",
			"debit",
			"credit",
			"against_voucher",
			"posting_date",
			"remarks",
		],
		order_by="creation asc, name asc",
	)


def build(connection, ledgers: Ledgers, voucher_type: str, voucher_no: str) -> dict | None:
	"""The voucher as Tally should have it, or None if the document has no entries (any more)."""
	entries = get_entries(connection.company, voucher_type, voucher_no)
	if not entries:
		return None
	money = {}  # (ledger, bill) -> debit minus credit
	groups = {}
	for e in entries:
		ledger = ledgers.get(e.account, e.party_type, e.party)
		groups[ledger.ledger_name] = ledger.ledger_group
		bill = (e.against_voucher or "") if e.party else None
		key = (ledger.ledger_name, bill)
		money[key] = flt(money.get(key, 0) + flt(e.debit, 2) - flt(e.credit, 2), 2)

	lines = []
	for name in groups:
		parts = [(bill, amount) for (ledger, bill), amount in money.items() if ledger == name and amount]
		if parts and all(bill is None for bill, _amount in parts):
			lines.append({"ledger": name, "amount": flt(sum(a for _b, a in parts), 2)})
			continue
		# One bill may be settled by another one of the same customer. The balance does not
		# change, but the bills do, so both sides are needed.
		for side in (1, -1):
			bills = [(bill, amount) for bill, amount in parts if amount * side > 0]
			if bills:
				lines.append(
					{
						"ledger": name,
						"amount": flt(sum(a for _b, a in bills), 2),
						"bills": [describe_bill(b, a, voucher_type, voucher_no) for b, a in bills],
					}
				)
	lines = [line for line in lines if line["amount"]]
	if not lines:
		return None
	lines.sort(key=lambda line: line["amount"] < 0)  # debits first, as people write them
	difference = flt(sum(line["amount"] for line in lines), 2)
	return {
		"doctype": voucher_type,
		"name": voucher_no,
		"date": str(entries[0].posting_date),
		"type": getattr(connection, get_type_field(voucher_type, voucher_no, lines, groups)),
		"text": get_text(entries, voucher_type, voucher_no),
		"reference": get_reference(voucher_type, voucher_no),
		"lines": lines,
		"groups": {line["ledger"]: groups[line["ledger"]] for line in lines},
		"difference": difference,
	}


def describe_bill(bill: str, amount: float, voucher_type: str, voucher_no: str) -> dict:
	if bill == voucher_no or (not bill and voucher_type in ("Sales Invoice", "Purchase Invoice")):
		return {"name": voucher_no, "type": "New Ref", "amount": amount}
	if bill:
		return {"name": bill, "type": "Agst Ref", "amount": amount}
	return {"name": "", "type": "On Account", "amount": amount}


def get_type_field(voucher_type: str, voucher_no: str, lines: list[dict], groups: dict) -> str:
	"""Tally tells its vouchers apart by what they do with cash and bank."""
	if voucher_type == "Sales Invoice":
		is_return = frappe.db.get_value(voucher_type, voucher_no, "is_return")
		return "credit_note_type" if is_return else "sales_type"
	if voucher_type == "Purchase Invoice":
		is_return = frappe.db.get_value(voucher_type, voucher_no, "is_return")
		return "debit_note_type" if is_return else "purchase_type"
	money = [line for line in lines if groups[line["ledger"]] in MONEY_GROUPS]
	if not money:
		return "journal_type"
	if len(money) == len(lines):
		return "contra_type"
	return "receipt_type" if sum(line["amount"] for line in money) > 0 else "payment_type"


def get_text(entries: list[dict], voucher_type: str, voucher_no: str) -> str:
	texts = [e.remarks for e in entries]
	if voucher_type == "Journal Entry":
		# What people wrote themselves. ERPNext does not always repeat it in the ledger.
		texts.insert(0, frappe.db.get_value(voucher_type, voucher_no, "user_remark"))
	for text in texts:
		text = clean_name(text)
		if text and text.lower() != "no remarks":
			return text[:500]
	return ""


def get_reference(voucher_type: str, voucher_no: str) -> str:
	"""The number on the bill of the supplier, which people look for in Tally."""
	if voucher_type != "Purchase Invoice":
		return voucher_no
	return clean_name(frappe.db.get_value(voucher_type, voucher_no, "bill_no")) or voucher_no


def fingerprint(voucher: dict | None) -> str:
	"""Changes when, and only when, the voucher in Tally has to change."""
	if not voucher:
		return ""
	parts = {key: voucher[key] for key in ("name", "date", "type", "text", "reference", "lines")}
	return hashlib.sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest()[:16]
