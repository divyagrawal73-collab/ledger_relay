#!/usr/bin/env python3
"""Ledger Relay agent.

Runs on the computer that has TallyPrime. It asks your own ERPNext site over HTTPS what
has changed in the books, passes it on to Tally, and reports what Tally said. It needs no
open ports and talks to nobody except your site and your Tally.

Only the Python standard library is used. Python 3.8 or newer.

Why nothing ends up in Tally twice: every voucher carries a mark in its narration with the
name and version of the ERPNext document. When an attempt had no clear answer, for example
because of a power cut, the site asks to "look" first, and the agent searches that day in
Tally for the mark before it does anything.
"""

import argparse
import http.client
import ipaddress
import json
import logging
import logging.handlers
import os
import platform
import re
import signal
import socket
import ssl
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import xml.etree.ElementTree as ET
from xml.sax.saxutils import escape, quoteattr

__version__ = "1.0.0"

log = logging.getLogger("ledger-relay")

API = "/api/method/ledger_relay.api.agent."
IS_WINDOWS = os.name == "nt"
MAX_BYTES = 100 * 1024 * 1024
READ_LEDGERS_EVERY = 600  # seconds
MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


class AuthError(Exception):
	"""The site refused the key."""


class SiteError(Exception):
	"""The site could not be reached or gave an unusable answer."""


class TallyDown(Exception):
	"""Tally did not take the message, so nothing has happened."""


class TallyUnclear(Exception):
	"""Tally may have acted on the message, but there is no usable answer."""


class TallyRefused(Exception):
	"""Tally said no, and why."""


# ---------------------------------------------------------------- the site


class NoRedirect(urllib.request.HTTPRedirectHandler):
	"""A redirect could carry the key to another host, so refuse it."""

	def redirect_request(self, req, fp, code, msg, headers, newurl):
		return None


class Site:
	def __init__(self, url, api_key, api_secret, timeout=60):
		parts = urllib.parse.urlsplit(url)
		if parts.scheme not in ("https", "http") or not parts.hostname:
			raise ValueError(f"Not a valid site address: {url!r}")
		if parts.scheme == "http" and not is_local_host(parts.hostname):
			raise ValueError("The site address must start with https://")
		self.url = f"{parts.scheme}://{parts.netloc}"
		self.auth = f"token {api_key}:{api_secret}"
		self.timeout = timeout
		self.opener = urllib.request.build_opener(
			NoRedirect(), urllib.request.HTTPSHandler(context=ssl.create_default_context())
		)

	def poll(self, **data):
		request = urllib.request.Request(
			self.url + API + "poll",
			data=json.dumps(data).encode(),
			headers={
				"Authorization": self.auth,
				"Frappe-Authorization-Source": "Tally Connection",
				"Content-Type": "application/json",
				"Accept": "application/json",
				"User-Agent": f"ledger-relay-agent/{__version__}",
			},
			method="POST",
		)
		try:
			with self.opener.open(request, timeout=self.timeout) as response:
				body = response.read(MAX_BYTES)
		except urllib.error.HTTPError as e:
			e.close()
			if e.code in (401, 403):
				raise AuthError(f"The site refused the key of this agent (HTTP {e.code})") from None
			raise SiteError(f"The site answered HTTP {e.code}") from None
		except (urllib.error.URLError, http.client.HTTPException, OSError) as e:
			raise SiteError(f"Could not reach the site: {getattr(e, 'reason', e)}") from None
		try:
			answer = json.loads(body)["message"]
		except (ValueError, KeyError, TypeError):
			answer = None
		if not isinstance(answer, dict):
			raise SiteError("The site gave an answer that is not from Ledger Relay")
		return answer


def is_local_host(host):
	if host == "localhost" or host.endswith((".localhost", ".local", ".test")):
		return True
	try:
		return ipaddress.ip_address(host).is_private
	except ValueError:
		return False


# ---------------------------------------------------------------- Tally


def tag(name, value):
	return f"<{name}>{escape(str(value))}</{name}>"


def tally_date(value):
	year, month, day = (int(part) for part in value.split("-"))
	return f"{day}-{MONTHS[month - 1]}-{year}"


def plain_date(text):
	"""Tally writes 20260401, or 1-Apr-26 where it formats the date for people."""
	found = re.fullmatch(r"(\d{1,2})-([A-Za-z]{3})-(\d{2}|\d{4})", text)
	if not found or found[2].title() not in MONTHS:
		return text
	return f"{found[3] if len(found[3]) == 4 else '20' + found[3]}{MONTHS.index(found[2].title()) + 1:02}{int(found[1]):02}"


def read_xml(text):
	"""Tally writes control characters and undeclared prefixes that XML does not allow."""
	text = re.sub(r"&#(x[0-9a-fA-F]+|\d+);", keep_allowed, text)
	text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]", "", text)
	text = re.sub(r"(</?)([A-Za-z_][\w.-]*):", r"\1\2_", text)
	text = re.sub(r"^\s*<\?xml[^>]*\?>", "", text)
	if re.search(r"<!(DOCTYPE|ENTITY)", text, re.I):
		raise TallyUnclear("Tally gave an answer with parts that do not belong there")
	try:
		return ET.fromstring(text.strip())
	except ET.ParseError:
		raise TallyUnclear(f"Tally gave an answer that is not XML: {text.strip()[:120]!r}") from None


def keep_allowed(match):
	code = match[1]
	number = int(code[1:], 16) if code[0] in "xX" else int(code)
	allowed = number in (9, 10, 13) or 32 <= number < 0xD800 or 0xE000 <= number < 0xFFFE
	return match[0] if allowed or 0x10000 <= number <= 0x10FFFF else ""


def words(element, name):
	return " ".join((element.findtext(name) or "").split())


def amount(text):
	"""Debit is positive for us and negative for Tally. In "-$10 @ ₹ 80/$ = -₹ 800.00" the last part counts."""
	text = (text or "").split("=")[-1]
	numbers = re.findall(r"[\d,]*\.?\d+", text)
	if not numbers:
		return 0.0
	value = float(numbers[-1].replace(",", ""))
	return value if "-" in text else -value


class Tally:
	def __init__(self, address="127.0.0.1:9000"):
		host, _, port = str(address).strip().partition(":")
		if not is_local_host(host):
			raise ValueError(f"{host} is not on the local network")
		self.host, self.port = host, int(port or 9000)
		self.company = ""

	def send(self, xml, timeout):
		"""Post one message. UTF-16 is what Tally needs for names in Indian scripts and for the rupee sign."""
		connection = http.client.HTTPConnection(self.host, self.port, timeout=10)
		try:
			try:
				connection.connect()
			except OSError as e:
				raise TallyDown(
					f"Tally does not answer at {self.host}:{self.port} ({e.strerror or e}). Is it running, and is its port on?"
				) from None
			connection.sock.settimeout(timeout)
			try:
				connection.request(
					"POST",
					"/",
					body=xml.encode("utf-16-le"),
					headers={"Content-Type": "text/xml;charset=utf-16", "Connection": "close"},
				)
				response = connection.getresponse()
				data = response.read(MAX_BYTES)
			except socket.timeout:
				raise TallyUnclear(f"Tally did not answer within {timeout} seconds") from None
			except (OSError, http.client.HTTPException) as e:
				raise TallyUnclear(f"The connection to Tally broke ({e})") from None
		finally:
			connection.close()
		if response.status != 200:
			raise TallyUnclear(f"Tally answered HTTP {response.status}")
		if data[:2] == b"\xff\xfe" or data[1:2] == b"\0":
			return data.decode("utf-16-le", "replace").lstrip("\ufeff")
		return data.decode("utf-8-sig", "replace")

	def load(self, xml, timeout=60):
		"""Import something and return the number Tally gave it. Raises TallyRefused if it did not work."""
		answer = read_xml(self.send(xml, timeout))
		reasons = [" ".join(e.text.split()) for e in answer.iter("LINEERROR") if e.text and e.text.strip()]
		counts = {}
		for name in ("CREATED", "ALTERED", "CANCELLED", "ERRORS", "EXCEPTIONS", "IGNORED"):
			found = next((e.text for e in answer.iter(name) if e.text and e.text.strip().isdigit()), None)
			if found is not None:
				counts[name] = int(found)
		if reasons or counts.get("ERRORS") or counts.get("EXCEPTIONS"):
			raise TallyRefused("; ".join(dict.fromkeys(reasons)) or "Tally reports an error without a reason")
		if not counts:
			status = next((e.text for e in answer.iter("STATUS") if e.text), "")
			said = " ".join(" ".join(answer.itertext()).split())[:300]
			if status.strip() == "0" or answer.tag != "ENVELOPE":
				raise TallyRefused(said or "Tally refused the message without a reason")
			raise TallyUnclear(f"Tally gave an unknown answer: {said}")
		if not (counts.get("CREATED") or counts.get("ALTERED") or counts.get("CANCELLED")):
			raise TallyRefused("Tally ignored it without a reason")
		number = next((e.text for e in answer.iter("LASTVCHID") if e.text), "") or ""
		return number.strip() if number.strip() != "0" else ""

	def read(self, kind, name, extra="", definition="", timeout=60):
		company = tag("SVCURRENTCOMPANY", self.company) if self.company else ""
		answer = read_xml(
			self.send(
				f"<ENVELOPE><HEADER><VERSION>1</VERSION><TALLYREQUEST>Export</TALLYREQUEST><TYPE>{kind}</TYPE>"
				f"<ID>{name}</ID></HEADER><BODY><DESC><STATICVARIABLES>{company}"
				f"<SVEXPORTFORMAT>$$SysName:XML</SVEXPORTFORMAT>{extra}</STATICVARIABLES>{definition}</DESC></BODY></ENVELOPE>",
				timeout,
			)
		)
		reason = next((e.text for e in answer.iter("LINEERROR") if e.text), None)
		status = answer.findtext("HEADER/STATUS") or "1"
		if reason or answer.tag == "RESPONSE" or status.strip() == "0":
			said = reason or " ".join(" ".join(answer.itertext()).split())
			raise TallyRefused(said[:300] or f"Tally could not give the {name}")
		return answer

	def names(self, name, element):
		found = []
		for item in self.read("Collection", name).iter(element):
			title = " ".join((item.get("NAME") or item.findtext("NAME") or "").split())
			if title:
				found.append(title)
		return found

	def companies(self):
		company, self.company = self.company, ""
		try:
			return self.names("List of Companies", "COMPANY")
		finally:
			self.company = company

	def ledgers(self):
		return self.names("List of Ledgers", "LEDGER")

	def vouchers(self, start, end):
		"""The vouchers of these days, as simple lists.

		The filter is there because Tally can take the current period instead of the wanted one."""
		first, last = start.replace("-", ""), end.replace("-", "")
		period = (
			f'<SVFROMDATE TYPE="Date">{tally_date(start)}</SVFROMDATE>'
			f'<SVTODATE TYPE="Date">{tally_date(end)}</SVTODATE>'
		)
		fields = (
			"Date,VoucherTypeName,VoucherNumber,Narration,MasterID,IsCancelled,IsOptional,AllLedgerEntries"
		)
		definition = (
			'<TDL><TDLMESSAGE><COLLECTION NAME="LedgerRelayVouchers"><TYPE>Voucher</TYPE>'
			f"<FETCH>{fields}</FETCH><FILTER>LedgerRelayDays</FILTER></COLLECTION>"
			'<SYSTEM TYPE="Formulae" NAME="LedgerRelayDays">'
			f'$Date &gt;= $$Date:"{first}" and $Date &lt;= $$Date:"{last}"</SYSTEM></TDLMESSAGE></TDL>'
		)
		found = []
		for v in self.read("Collection", "LedgerRelayVouchers", period, definition, timeout=300).iter(
			"VOUCHER"
		):
			day = plain_date(words(v, "DATE"))
			if len(day) != 8 or not day.isdigit():
				continue
			date = f"{day[:4]}-{day[4:6]}-{day[6:]}"
			if not start <= date <= end or words(v, "ISOPTIONAL") == "Yes":
				continue
			found.append(
				{
					"date": date,
					"type": words(v, "VOUCHERTYPENAME") or v.get("VCHTYPE") or "",
					"number": words(v, "VOUCHERNUMBER"),
					"narration": words(v, "NARRATION"),
					"master_id": words(v, "MASTERID"),
					"cancelled": words(v, "ISCANCELLED") == "Yes",
					"lines": voucher_lines(v),
				}
			)
		return found


def voucher_lines(v):
	"""Vouchers show their ledgers in one list. In item invoices the sales ledgers sit below the items."""
	entries = v.findall("ALLLEDGERENTRIES.LIST")
	if not entries:
		entries = v.findall("LEDGERENTRIES.LIST")
		for items in ("ALLINVENTORYENTRIES.LIST", "INVENTORYENTRIES.LIST"):
			entries += v.findall(f"{items}/ACCOUNTINGALLOCATIONS.LIST")
	return [
		{"ledger": words(e, "LEDGERNAME"), "amount": round(amount(e.findtext("AMOUNT")), 2)}
		for e in entries
		if words(e, "LEDGERNAME")
	]


# ---------------------------------------------------------------- the agent


class Agent:
	def __init__(self, site, tally, folder):
		self.site, self.tally, self.folder = site, tally, folder
		self.instance = self.get_instance()
		self.stop = threading.Event()
		self.results, self.found, self.openings_done = [], None, False
		self.known = None  # ledgers in Tally, in small letters
		self.names = None  # the same as Tally writes them, when the site has to hear about them
		self.names_read = 0.0
		self.failures = 0
		self.state = None
		self.list_works = False  # whether Tally has listed a voucher that was just made
		self.stopped = None  # why nothing more may be sent until somebody has looked

	def get_instance(self):
		"""Names this installation, so that the site can tell two agents with the same key apart."""
		path = os.path.join(self.folder, "instance.txt")
		try:
			with open(path, encoding="ascii") as f:  # nosemgrep
				name = f.read().strip()
			if name:
				return name
		except (OSError, ValueError):
			pass
		name = uuid.uuid4().hex
		with open(path, "w", encoding="ascii") as f:  # nosemgrep
			f.write(name)
		return name

	def look_at_tally(self):
		"""Whether Tally is ready for work, and what to show about it on the site."""
		if self.stopped:
			return False, self.stopped
		if not self.tally.company:
			return False, "Connected. Asking Tally in a moment."
		try:
			companies = self.tally.companies()
			wanted = self.tally.company.casefold()
			if wanted not in [name.casefold() for name in companies]:
				open_now = ", ".join(companies[:10]) or "none"
				return False, f'Open the company "{self.tally.company}" in Tally. Open now: {open_now}'
			if self.known is None or time.monotonic() - self.names_read > READ_LEDGERS_EVERY:
				self.names = self.tally.ledgers()
				self.known = {name.casefold() for name in self.names}
				self.names_read = time.monotonic()
			return True, f'Tally is ready with the company "{self.tally.company}"'
		except (TallyDown, TallyUnclear, TallyRefused) as e:
			self.known = None
			return False, str(e)

	def poll(self):
		"""One round. Returns how many seconds to wait before the next one."""
		ready, state = self.look_at_tally()
		if state != self.state:
			log.info(state)
			self.state = state
		answer = self.site.poll(
			instance=self.instance,
			results=self.results,
			found=self.found,
			ready=ready,
			state=state,
			ledgers=self.names,
			openings_done=self.openings_done,
			version=__version__,
			platform=f"{platform.system()} {platform.release()}"[:100],
		)
		self.results, self.found, self.names, self.openings_done = [], None, None, False
		company = str(answer.get("company") or "")
		if company != self.tally.company:
			self.tally.company, self.known = company, None
			return 0
		if answer.get("openings") is not None:
			self.make_openings(answer["openings"])
		if answer.get("work"):
			self.do_all(answer["work"])
		if answer.get("read"):
			self.read_back(answer["read"])
		busy = self.results or self.found or self.openings_done
		return 0 if busy else min(max(float(answer.get("ask_in") or 1), 1), 300)

	def make_openings(self, ledgers):
		try:
			for name, xml in ledgers.items():
				if name.casefold() in self.known:  # such as "Cash", which every company has
					self.tally.load(xml["alter"])
				else:
					self.make_ledger(name, xml["create"])
			self.openings_done = True
		except TallyRefused as e:
			log.error("Opening balances: %s", e)
			self.state = None
		except (TallyDown, TallyUnclear) as e:
			log.warning("Opening balances: %s. Trying again.", e)
			self.known = None

	def make_ledger(self, name, xml):
		"""Make the ledger if Tally does not have it. One that exists is never changed."""
		if name.casefold() in self.known:
			return
		try:
			self.tally.load(xml)
		except TallyRefused as e:
			raise TallyRefused(f'Ledger "{name}": {e}') from None
		self.known.add(name.casefold())
		log.info('Made the ledger "%s"', name)

	def do_all(self, work):
		down = None
		for step in work:
			result = {k: step.get(k) for k in ("id", "attempt", "look", "fingerprint", "type", "date")}
			if down or self.stop.is_set():
				result.update(status="not tried", message=down or "The agent was stopped")
			else:
				try:
					result.update(status="done", master_id=self.do(step))
					down = self.stopped
				except TallyRefused as e:
					result.update(status="failed", message=str(e))
				except TallyDown as e:
					down = str(e)
					result.update(status="not tried", message=down)
				except TallyUnclear as e:
					down = str(e)
					result.update(status="unclear", message=down)
				except Exception as e:
					log.exception("Unexpected error")
					result.update(status="unclear", message=f"{type(e).__name__}: {e}"[:300])
			log.info(
				"%s %s: %s %s",
				step.get("do"),
				step.get("mark"),
				result["status"],
				result.get("message") or "",
			)
			self.results.append(result)
		if down:
			self.known = None

	def do(self, step):
		"""Do one step and return the number of the voucher inside Tally."""
		if step["do"] == "create":
			if step.get("look"):
				there = self.find(step)
				if there and not there["cancelled"]:
					return there["master_id"]
			for name, xml in step["ledgers"].items():
				self.make_ledger(name, xml)
			number = self.tally.load(step["xml"])
			if not self.list_works:
				try:
					self.list_works = self.find({**step, "master_id": number}) is not None
				except TallyRefused as e:
					log.error("Tally does not list its vouchers: %s", e)
				if not self.list_works:
					self.stopped = (
						"Tally took a voucher but does not list it, so a repetition could not be noticed. "
						"Nothing more is sent. Please report this, with the version of TallyPrime."
					)
			return number
		if step["do"] == "cancel":
			return self.cancel(step)
		raise TallyRefused("This agent is too old for that. Download the newest one.")

	def cancel(self, step):
		number = step.get("master_id")
		if step.get("look") or not number:
			there = self.find(step)
			if there and there["cancelled"]:
				return ""
			number = there["master_id"] if there else number
		if not number:
			raise TallyRefused("The voucher is not in Tally on that day any more")
		company = tag("SVCURRENTCOMPANY", self.tally.company)
		self.tally.load(
			"<ENVELOPE><HEADER><VERSION>1</VERSION><TALLYREQUEST>Import</TALLYREQUEST><TYPE>Data</TYPE>"
			f"<ID>Vouchers</ID></HEADER><BODY><DESC><STATICVARIABLES>{company}</STATICVARIABLES></DESC><DATA>"
			f'<TALLYMESSAGE><VOUCHER DATE="{tally_date(step["date"])}" TAGNAME="MASTER ID" TAGVALUE="{int(number)}"'
			f' ACTION="Cancel" VCHTYPE={quoteattr(step["type"])}>{tag("NARRATION", step["reason"])}</VOUCHER>'
			"</TALLYMESSAGE></DATA></BODY></ENVELOPE>"
		)
		return ""

	def find(self, step):
		found = self.tally.vouchers(step["date"], step["date"])
		marked = [v for v in found if v["narration"].endswith(step["mark"])]
		if not marked and step.get("master_id"):
			marked = [v for v in found if v["master_id"] == step["master_id"]]
		return next((v for v in marked if not v["cancelled"]), marked[0] if marked else None)

	def read_back(self, task):
		answer = {k: task[k] for k in ("check", "from", "to")}
		try:
			answer["vouchers"] = self.tally.vouchers(task["from"], task["to"])
		except (TallyDown, TallyUnclear) as e:
			log.warning("Could not read the vouchers: %s. Trying again.", e)
			self.known = None
			self.stop.wait(5)
			return
		except TallyRefused as e:
			answer["error"] = str(e)
		self.found = answer

	def run(self):
		log.info("Ledger Relay agent %s started for %s", __version__, self.site.url)
		while not self.stop.is_set():
			try:
				wait = self.poll()
				if self.failures:
					log.info("Connected to the site again")
				self.failures = 0
			except AuthError as e:
				self.failures += 1
				wait = 60
				if self.failures == 1:
					log.error("%s. Download the agent again from the Tally Connection page.", e)
			except SiteError as e:
				self.failures += 1
				wait = min(60, 2 ** min(self.failures, 6))
				if self.failures in (1, 10, 100):
					log.warning("%s. Trying again.", e)
			except Exception:
				self.failures += 1
				wait = 60
				log.exception("Unexpected error")
			self.stop.wait(wait)
		if self.results or self.found:
			try:
				self.site.poll(instance=self.instance, results=self.results, found=self.found)
			except (AuthError, SiteError) as e:
				log.warning("%s. The next start will look into Tally first.", e)
		log.info("Ledger Relay agent stopped")


# ---------------------------------------------------------------- start-up


class SingleInstance:
	def __init__(self, folder):
		self.path = os.path.join(folder, "agent.lock")
		self.file = None

	def acquire(self):
		self.file = open(self.path, "a+")  # nosemgrep
		try:
			if IS_WINDOWS:
				import msvcrt

				self.file.seek(0)
				msvcrt.locking(self.file.fileno(), msvcrt.LK_NBLCK, 1)
			else:
				import fcntl

				fcntl.flock(self.file, fcntl.LOCK_EX | fcntl.LOCK_NB)
		except OSError:
			self.file.close()
			return False
		return True


def load_config(folder):
	path = os.path.join(folder, "config.json")
	with open(path, encoding="utf-8-sig") as f:  # nosemgrep
		config = json.load(f)
	missing = [k for k in ("site", "api_key", "api_secret") if not config.get(k)]
	if missing:
		raise ValueError(f"{path} has no {', '.join(missing)}")
	return config


def set_up_log(folder):
	handlers = [
		logging.handlers.RotatingFileHandler(
			os.path.join(folder, "agent.log"), maxBytes=1024 * 1024, backupCount=3, encoding="utf-8"
		)
	]
	if sys.stderr:
		handlers.append(logging.StreamHandler())
	logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", handlers=handlers)


def main(argv=None):
	parser = argparse.ArgumentParser(description="Ledger Relay agent")
	parser.add_argument("--folder", default=os.path.dirname(os.path.abspath(__file__)))
	parser.add_argument("--version", action="version", version=__version__)
	args = parser.parse_args(argv)
	set_up_log(args.folder)
	lock = SingleInstance(args.folder)
	if not lock.acquire():
		log.error("Another Ledger Relay agent is already running from this folder")
		return 3
	try:
		config = load_config(args.folder)
		site = Site(config["site"], config["api_key"], config["api_secret"])
		agent = Agent(site, Tally(config.get("tally") or "127.0.0.1:9000"), args.folder)
	except (OSError, ValueError) as e:
		log.error("The agent cannot start: %s", e)
		return 2
	signal.signal(signal.SIGINT, lambda *_: agent.stop.set())
	signal.signal(signal.SIGTERM, lambda *_: agent.stop.set())
	agent.run()
	return 0


if __name__ == "__main__":
	sys.exit(main())
