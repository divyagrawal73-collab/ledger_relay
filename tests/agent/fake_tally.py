"""A stand-in for TallyPrime, for tests only.

It follows what https://help.tallysolutions.com/sample-xml/ says and is stricter than that
where the agent could be careless. It is not Tally: passing here does not prove that the
real one behaves the same."""

import http.server
import re
import threading
import xml.etree.ElementTree as ET
from xml.sax.saxutils import escape, quoteattr

GROUPS = {
	"Bank Accounts", "Bank OD A/c", "Branch / Divisions", "Capital Account", "Cash-in-Hand", "Current Assets",
	"Current Liabilities", "Deposits (Asset)", "Direct Expenses", "Direct Incomes", "Duties & Taxes",
	"Fixed Assets", "Indirect Expenses", "Indirect Incomes", "Investments", "Loans & Advances (Asset)",
	"Loans (Liability)", "Misc. Expenses (ASSET)", "Provisions", "Purchase Accounts", "Reserves & Surplus",
	"Sales Accounts", "Secured Loans", "Stock-in-Hand", "Sundry Creditors", "Sundry Debtors", "Suspense A/c",
	"Unsecured Loans",
}  # fmt: skip
MONEY = {"Bank Accounts", "Bank OD A/c", "Cash-in-Hand"}
TYPES = {"Sales", "Purchase", "Credit Note", "Debit Note", "Receipt", "Payment", "Contra", "Journal"}
MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]


class Refused(Exception):
	pass


class FakeTally:
	def __init__(self, company="Relay Shop (Tally)"):
		self.companies = {company: {"ledgers": {}, "vouchers": {}}}
		self.add_ledger(company, "Cash", "Cash-in-Hand")
		self.add_ledger(company, "Profit & Loss A/c", "Primary")
		self.next_id = 100
		self.break_after = 0  # act on this many messages, but close the line instead of answering
		self.break_before = 0  # close the line without acting
		self.imports = 0
		self.hide_vouchers = False
		self.lock = threading.Lock()
		fake = self

		class Handler(http.server.BaseHTTPRequestHandler):
			def do_POST(self):
				body = self.rfile.read(int(self.headers["Content-Length"]))
				assert "utf-16" in self.headers["Content-Type"]
				xml = body.decode("utf-16-le")
				importing = "<TALLYREQUEST>Import</TALLYREQUEST>" in xml and "<VOUCHER " in xml
				with fake.lock:
					if importing and fake.break_before:
						fake.break_before -= 1
						return self.close()
					answer = fake.answer(xml)
					if importing and fake.break_after:
						fake.break_after -= 1
						return self.close()
				data = answer.encode("utf-16-le")
				self.send_response(200)
				self.send_header("Content-Type", "text/xml; charset=utf-16")
				self.send_header("Content-Length", str(len(data)))
				self.end_headers()
				self.wfile.write(data)

			def close(self):
				self.close_connection = True
				self.connection.close()

			def log_message(self, *args):
				pass

		class Server(http.server.ThreadingHTTPServer):
			daemon_threads = True

			def handle_error(self, request, client_address):
				pass

		self.server = Server(("127.0.0.1", 0), Handler)
		self.port = self.server.server_address[1]
		self.address = f"127.0.0.1:{self.port}"
		threading.Thread(target=self.server.serve_forever, daemon=True).start()

	def stop(self):
		self.server.shutdown()
		self.server.server_close()

	# ---------------------------------------------------------- content

	def add_ledger(self, company, name, group, opening=0.0):
		self.companies[company]["ledgers"][name.casefold()] = {
			"name": name,
			"group": group,
			"opening": opening,
		}

	def balances(self, company=None):
		"""Closing balance of each ledger, debit positive."""
		books = self.companies[company or next(iter(self.companies))]
		totals = {ledger["name"]: ledger["opening"] for ledger in books["ledgers"].values()}
		for v in books["vouchers"].values():
			if not v["cancelled"]:
				for name, amount, _bills in v["lines"]:
					totals[books["ledgers"][name.casefold()]["name"]] += amount
		return {name: round(total, 2) for name, total in totals.items() if abs(total) > 0.004}

	def live(self, company=None):
		books = self.companies[company or next(iter(self.companies))]
		return [v for v in books["vouchers"].values() if not v["cancelled"]]

	# ---------------------------------------------------------- messages

	def answer(self, xml):
		try:
			root = ET.fromstring(xml)
		except ET.ParseError:
			return "<RESPONSE>Unknown Request, cannot be processed</RESPONSE>"
		request = root.findtext("HEADER/TALLYREQUEST")
		report = root.findtext("HEADER/ID")
		variables = root.find("BODY/DESC/STATICVARIABLES")
		company = variables.findtext("SVCURRENTCOMPANY") if variables is not None else None
		if report == "List of Companies":
			return self.collection("".join(self.named("COMPANY", name) for name in self.companies))
		if company not in self.companies:
			return f"<ENVELOPE><HEADER><VERSION>1</VERSION><STATUS>0</STATUS></HEADER><BODY><DATA><LINEERROR>Could not set &apos;SVCurrentCompany&apos; to &apos;{escape(company or '')}&apos;</LINEERROR></DATA></BODY></ENVELOPE>"
		books = self.companies[company]
		if request == "Export" and report == "List of Ledgers":
			return self.collection(
				"".join(self.named("LEDGER", x["name"]) for x in books["ledgers"].values())
			)
		if request == "Export" and root.findtext("HEADER/TYPE") == "Collection":
			return self.vouchers(books, variables, root.find("BODY/DESC/TDL/TDLMESSAGE"), report)
		if request == "Import":
			return self.load(books, report, root)
		return "<RESPONSE>Unknown Request, cannot be processed</RESPONSE>"

	def named(self, element, name):
		return f'<{element} NAME={quoteattr(name)} RESERVEDNAME=""><NAME TYPE="String">{escape(name)}</NAME></{element}>'

	def collection(self, content):
		return f"<ENVELOPE><HEADER><VERSION>1</VERSION><STATUS>1</STATUS></HEADER><BODY><DESC></DESC><DATA><COLLECTION>{content}</COLLECTION></DATA></BODY></ENVELOPE>"

	def load(self, books, report, root):
		count = {"CREATED": 0, "ALTERED": 0, "CANCELLED": 0, "ERRORS": 0}
		errors, last = "", 0
		for message in root.iter("TALLYMESSAGE"):
			for item in message:
				try:
					if item.tag == "LEDGER" and report == "All Masters":
						count[self.load_ledger(books, item)] += 1
					elif item.tag == "VOUCHER" and report == "Vouchers":
						self.imports += 1
						done, last = self.load_voucher(books, item)
						count[done] += 1
					else:
						raise Refused(f"Unknown object {item.tag}")
				except Refused as e:
					count["ERRORS"] += 1
					errors += f"<LINEERROR>{escape(str(e))}</LINEERROR>"
		numbers = "".join(f"<{k}>{v}</{k}>" for k, v in count.items())
		return f"<ENVELOPE><HEADER><VERSION>1</VERSION><STATUS>1</STATUS></HEADER><BODY><DATA><IMPORTRESULT>{errors}{numbers}<DELETED>0</DELETED><LASTVCHID>{last}</LASTVCHID><LASTMID>0</LASTMID><COMBINED>0</COMBINED><IGNORED>0</IGNORED></IMPORTRESULT></DATA></BODY></ENVELOPE>"

	def load_ledger(self, books, item):
		name, group = item.findtext("NAME"), item.findtext("PARENT")
		if item.get("ACTION") == "Alter":
			if name.casefold() not in books["ledgers"]:
				raise Refused(f"Ledger '{name}' does not exist!")
			books["ledgers"][name.casefold()]["opening"] = -float(item.findtext("OPENINGBALANCE"))
			return "ALTERED"
		if item.get("ACTION") != "Create" or item.get("NAME") != name:
			raise Refused("Bad ledger")
		if group not in GROUPS:
			raise Refused(f"Group '{group}' does not exist!")
		if name.casefold() in books["ledgers"]:
			raise Refused(f"Duplicate ledger '{name}'")
		opening = -float(item.findtext("OPENINGBALANCE") or 0)
		books["ledgers"][name.casefold()] = {"name": name, "group": group, "opening": opening}
		return "CREATED"

	def load_voucher(self, books, v):
		if v.get("ACTION") == "Cancel":
			return "CANCELLED", self.cancel(books, v)
		if v.get("ACTION") != "Create":
			raise Refused("Bad action")
		kind, date = v.findtext("VOUCHERTYPENAME"), v.findtext("DATE")
		if kind not in TYPES or v.get("VCHTYPE") != kind:
			raise Refused(f"Voucher type '{kind}' does not exist!")
		if not re.fullmatch(r"\d{8}", date or ""):
			raise Refused("Voucher date is missing")
		lines, groups = [], []
		for e in v.findall("ALLLEDGERENTRIES.LIST"):
			name = e.findtext("LEDGERNAME")
			if name.casefold() not in books["ledgers"]:
				raise Refused(f"Ledger '{name}' does not exist!")
			group = books["ledgers"][name.casefold()]["group"]
			if group == "Stock-in-Hand":
				raise Refused("Stock ledgers take no vouchers")
			amount = e.findtext("AMOUNT")
			if not re.fullmatch(r"-?\d+\.\d\d", amount or "") or not float(amount):
				raise Refused(f"Bad amount {amount}")
			amount = -float(amount)
			if e.findtext("ISDEEMEDPOSITIVE") != ("Yes" if amount > 0 else "No"):
				raise Refused("The sign does not fit the side")
			bills = [
				(b.findtext("BILLTYPE"), b.findtext("NAME") or "", -float(b.findtext("AMOUNT")))
				for b in e.findall("BILLALLOCATIONS.LIST")
			]
			if bills and abs(sum(b[2] for b in bills) - amount) > 0.004:
				raise Refused("Bills do not add up")
			if any((kind_ == "On Account") == bool(name_) for kind_, name_, _a in bills):
				raise Refused("Bad bill reference")
			lines.append((name, amount, bills))
			groups.append(group)
		total = sum(amount for _n, amount, _b in lines)
		if not lines or abs(total) > 0.004:
			raise Refused(f"Voucher totals do not match! Diff: {total:.2f}")
		money = [g in MONEY for g in groups]
		if (kind == "Contra" and not all(money)) or (kind == "Journal" and any(money)):
			raise Refused(f"Cash and bank do not fit a {kind} voucher")
		if kind in ("Receipt", "Payment") and not any(money):
			raise Refused(f"A {kind} voucher needs cash or bank")
		self.next_id += 1
		books["vouchers"][self.next_id] = {
			"id": self.next_id,
			"date": date,
			"type": kind,
			"number": v.findtext("VOUCHERNUMBER"),
			"narration": v.findtext("NARRATION"),
			"lines": lines,
			"cancelled": False,
		}
		return "CREATED", self.next_id

	def cancel(self, books, v):
		day, month, year = v.get("DATE").split("-")
		date = f"{year}{MONTHS.index(month) + 1:02d}{int(day):02d}"
		key = {"MASTER ID": "id", "Voucher Number": "number"}.get(v.get("TAGNAME"))
		for voucher in books["vouchers"].values():
			if (
				str(voucher[key]) == v.get("TAGVALUE")
				and voucher["date"] == date
				and voucher["type"] == v.get("VCHTYPE")
				and not voucher["cancelled"]
			):
				voucher.update(cancelled=True, narration=v.findtext("NARRATION"))
				return voucher["id"]
		raise Refused("Voucher does not exist!")

	def vouchers(self, books, variables, definition, report):
		collection = definition.find("COLLECTION")
		assert collection.get("NAME") == report and collection.findtext("TYPE") == "Voucher"
		assert "AllLedgerEntries" in collection.findtext("FETCH").split(",")
		formula = definition.find("SYSTEM")
		assert formula.get("NAME") == collection.findtext("FILTER")
		limits = re.fullmatch(r'\$Date >= \$\$Date:"(\d{8})" and \$Date <= \$\$Date:"(\d{8})"', formula.text)

		def day(name):
			element = variables.find(name)
			assert element.get("TYPE") == "Date", "Tally would silently take the current period"
			d, m, y = element.text.split("-")
			return f"{y}{MONTHS.index(m) + 1:02d}{int(d):02d}"

		start, end, content = day("SVFROMDATE"), day("SVTODATE"), ""
		assert limits.groups() == (start, end)
		if self.hide_vouchers:
			return self.collection("")
		for v in books["vouchers"].values():
			if not start <= v["date"] <= end:
				continue
			entries = "" if v["cancelled"] else "".join(
				f"<ALLLEDGERENTRIES.LIST><LEDGERNAME>{escape(n)}</LEDGERNAME><GSTCLASS>&#4; Not Applicable</GSTCLASS>"
				f"<AMOUNT>{-a:.2f}</AMOUNT></ALLLEDGERENTRIES.LIST>"
				for n, a, _b in v["lines"]
			)  # fmt: skip
			content += (
				f'<VOUCHER REMOTEID="x-{v["id"]}" VCHTYPE="{v["type"]}" ACTION="Create">'
				f'<DATE TYPE="Date">{v["date"]}</DATE>'
				f"<NARRATION>{escape(v['narration'] or '')}</NARRATION>"
				f"<VOUCHERTYPENAME>{v['type']}</VOUCHERTYPENAME><VOUCHERNUMBER>{escape(v['number'] or '')}</VOUCHERNUMBER>"
				f"<ISCANCELLED>{'Yes' if v['cancelled'] else 'No'}</ISCANCELLED><MASTERID TYPE='Number'> {v['id']}</MASTERID>"
				f'{entries}<UDF:ODD.LIST DESC="`Odd`"><UDF:ODD>&#4;</UDF:ODD></UDF:ODD.LIST></VOUCHER>'
			)
		return self.collection(content)
