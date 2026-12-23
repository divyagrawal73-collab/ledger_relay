"""Writes the messages Tally reads. The format is described at
https://help.tallysolutions.com/sample-xml/ and in the pages around it.

In Tally a debit is a negative amount with ISDEEMEDPOSITIVE = Yes."""

import re
from xml.sax.saxutils import escape, quoteattr

from frappe.utils import getdate

from ledger_relay.ledgers import PARTY_GROUPS

MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def text(value) -> str:
	"""Escaped, and without the characters XML does not allow."""
	return escape(re.sub(r"[^\t\n\r\x20-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]", "", str(value)))


def tag(name: str, value) -> str:
	return f"<{name}>{text(value)}</{name}>"


def money(amount: float) -> str:
	"""ERPNext debit is positive, Tally debit is negative."""
	return f"{-amount:.2f}" if amount else "0.00"


def short_date(value) -> str:
	d = getdate(value)
	return f"{d.day}-{MONTHS[d.month - 1]}-{d.year}"


def envelope(company: str, report: str, messages: list[str]) -> str:
	return (
		"<ENVELOPE><HEADER><VERSION>1</VERSION><TALLYREQUEST>Import</TALLYREQUEST><TYPE>Data</TYPE>"
		f"<ID>{report}</ID></HEADER><BODY><DESC><STATICVARIABLES>{tag('SVCURRENTCOMPANY', company)}"
		"</STATICVARIABLES></DESC><DATA>"
		+ "".join(f"<TALLYMESSAGE>{m}</TALLYMESSAGE>" for m in messages)
		+ "</DATA></BODY></ENVELOPE>"
	)


def ledger(name: str, group: str, opening: float = 0) -> str:
	parts = [tag("NAME", name), tag("PARENT", group)]
	if group in PARTY_GROUPS:
		parts.append("<ISBILLWISEON>Yes</ISBILLWISEON>")
	if opening:
		parts.append(tag("OPENINGBALANCE", money(opening)))
	return f'<LEDGER NAME={quoteattr(text_only(name))} ACTION="Create">{"".join(parts)}</LEDGER>'


def opening(name: str, balance: float) -> str:
	"""For a ledger that exists, such as "Cash", which every new company has."""
	return (
		f'<LEDGER NAME={quoteattr(text_only(name))} ACTION="Alter">'
		f"{tag('NAME', name)}{tag('OPENINGBALANCE', money(balance))}</LEDGER>"
	)


def text_only(value: str) -> str:
	return re.sub(r"[\x00-\x1f\x7f]", "", value)


def marker(doctype_name: str, print_: str) -> str:
	"""Ends the narration. It tells which document and which version of it this voucher is."""
	return f"[ERPNext {doctype_name} {print_[:8]}]"


def voucher(v: dict, print_: str) -> str:
	party = next((line["ledger"] for line in v["lines"] if line.get("bills")), None)
	narration = f"{v['text']} {marker(v['name'], print_)}".strip()
	parts = [
		tag("DATE", v["date"].replace("-", "")),
		tag("EFFECTIVEDATE", v["date"].replace("-", "")),
		tag("VOUCHERTYPENAME", v["type"]),
		tag("VOUCHERNUMBER", v["name"]),
		tag("REFERENCE", v["reference"]),
		"<PERSISTEDVIEW>Accounting Voucher View</PERSISTEDVIEW><ISINVOICE>No</ISINVOICE>",
		tag("NARRATION", narration),
	]
	if party:
		parts.append(tag("PARTYLEDGERNAME", party))
	for line in v["lines"]:
		parts.append(entry(line))
	return (
		f'<VOUCHER VCHTYPE={quoteattr(v["type"])} ACTION="Create" OBJVIEW="Accounting Voucher View">'
		+ "".join(parts)
		+ "</VOUCHER>"
	)


def entry(line: dict) -> str:
	debit = "Yes" if line["amount"] > 0 else "No"
	parts = [
		tag("LEDGERNAME", line["ledger"]),
		tag("ISDEEMEDPOSITIVE", debit),
		tag("ISPARTYLEDGER", "Yes" if line.get("bills") else "No"),
		tag("ISLASTDEEMEDPOSITIVE", debit),
		tag("AMOUNT", money(line["amount"])),
	]
	for bill in line.get("bills") or []:
		name = tag("NAME", bill["name"]) if bill["name"] else ""
		parts.append(
			f"<BILLALLOCATIONS.LIST>{name}{tag('BILLTYPE', bill['type'])}"
			f"{tag('AMOUNT', money(bill['amount']))}</BILLALLOCATIONS.LIST>"
		)
	return f"<ALLLEDGERENTRIES.LIST>{''.join(parts)}</ALLLEDGERENTRIES.LIST>"


def cancel(voucher_type: str, date, tag_name: str, value: str, reason: str) -> str:
	return (
		f'<VOUCHER DATE="{short_date(date)}" TAGNAME="{tag_name}" TAGVALUE={quoteattr(text_only(value))}'
		f' ACTION="Cancel" VCHTYPE={quoteattr(voucher_type)}>{tag("NARRATION", reason)}</VOUCHER>'
	)
