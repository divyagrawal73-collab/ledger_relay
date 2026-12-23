"""The agent against a made-up site and the stand-in for Tally. No Frappe needed:
python -m unittest discover -s tests/agent"""

import os
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [HERE, os.path.join(HERE, "..", "..", "ledger_relay", "public", "agent")]

import agent  # noqa: E402
from fake_tally import FakeTally  # noqa: E402

COMPANY = "Relay Shop (Tally)"


def message(report, content):
	return (
		"<ENVELOPE><HEADER><VERSION>1</VERSION><TALLYREQUEST>Import</TALLYREQUEST><TYPE>Data</TYPE>"
		f"<ID>{report}</ID></HEADER><BODY><DESC><STATICVARIABLES><SVCURRENTCOMPANY>{COMPANY}</SVCURRENTCOMPANY>"
		f"</STATICVARIABLES></DESC><DATA><TALLYMESSAGE>{content}</TALLYMESSAGE></DATA></BODY></ENVELOPE>"
	)


def ledger(name, group):
	return message("All Masters", f'<LEDGER NAME="{name}" ACTION="Create"><NAME>{name}</NAME><PARENT>{group}</PARENT></LEDGER>')  # fmt: skip


def create(name="INV-1", amount=100.0, look=False, customer="चाय Shop ₹", **more):
	mark = f"[ERPNext {name} 0123abcd]"
	entries = "".join(
		f"<ALLLEDGERENTRIES.LIST><LEDGERNAME>{who}</LEDGERNAME><ISDEEMEDPOSITIVE>{side}</ISDEEMEDPOSITIVE>"
		f"<AMOUNT>{value:.2f}</AMOUNT></ALLLEDGERENTRIES.LIST>"
		for who, side, value in ((customer, "Yes", -amount), ("Sales", "No", amount))
	)
	xml = message(
		"Vouchers",
		'<VOUCHER VCHTYPE="Sales" ACTION="Create"><DATE>20260401</DATE><VOUCHERTYPENAME>Sales</VOUCHERTYPENAME>'
		f"<VOUCHERNUMBER>{name}</VOUCHERNUMBER><NARRATION>Tea {mark}</NARRATION>{entries}</VOUCHER>",
	)
	return {
		"id": name, "attempt": 1, "look": look, "do": "create", "date": "2026-04-01", "mark": mark, "type": "Sales",
		"fingerprint": "0123abcd", "xml": xml,
		"ledgers": {customer: ledger(customer, "Sundry Debtors"), "Sales": ledger("Sales", "Sales Accounts")}, **more,
	}  # fmt: skip


def cancel(name="INV-1", master_id="", look=False):
	mark = f"[ERPNext {name} 0123abcd]"
	return {
		"id": name, "attempt": 2, "look": look, "do": "cancel", "date": "2026-04-01", "mark": mark, "type": "Sales",
		"master_id": master_id, "fingerprint": "0123abcd", "reason": f"Changed in ERPNext {mark}",
	}  # fmt: skip


class FakeSite:
	url = "https://erp.example"

	def __init__(self):
		self.answers, self.heard = [], []

	def poll(self, **data):
		self.heard.append(data)
		if self.answers and isinstance(self.answers[0], Exception):
			raise self.answers.pop(0)
		extra = self.answers.pop(0) if self.answers and data["ready"] else {}
		return {"company": COMPANY, "work": [], "read": None, "openings": None, "ask_in": 30, **extra}


class AgentTest(unittest.TestCase):
	def setUp(self):
		self.tally = FakeTally(COMPANY)
		self.addCleanup(self.tally.stop)
		self.folder = tempfile.TemporaryDirectory()
		self.addCleanup(self.folder.cleanup)
		self.site = FakeSite()
		self.agent = agent.Agent(self.site, agent.Tally(self.tally.address), self.folder.name)
		self.agent.poll()  # learns the name of the company

	def work(self, *steps):
		self.site.answers.append({"work": list(steps)})
		self.agent.poll()
		return self.agent.results

	def test_stops_if_tally_does_not_list_what_it_took(self):
		self.tally.hide_vouchers = True
		first, second = self.work(create(1), create(2))
		self.assertEqual((first["status"], second["status"]), ("done", "not tried"))
		self.site.answers.append({"work": [create(2)]})
		self.agent.poll()
		self.agent.poll()
		self.assertFalse(self.site.heard[-1]["ready"])
		self.assertIn("does not list it", self.site.heard[-1]["state"])
		self.assertEqual(len(self.tally.live()), 1)

	def test_dates_as_people_write_them(self):
		for text, date in (
			("20260401", "20260401"),
			("1-Apr-26", "20260401"),
			("12-Dec-2026", "20261212"),
			("", ""),
		):
			self.assertEqual(agent.plain_date(text), date)

	def test_creates_ledgers_and_voucher(self):
		(result,) = self.work(create())
		self.assertEqual((result["status"], result["master_id"]), ("done", "101"))
		self.assertEqual(self.tally.balances(), {"चाय Shop ₹": 100.0, "Sales": -100.0})
		self.agent.poll()
		self.assertEqual(self.site.heard[-1]["results"], [result])
		self.assertEqual(self.agent.results, [])

	def test_existing_ledger_is_left_alone(self):
		self.tally.add_ledger(COMPANY, "SALES", "Direct Incomes")
		(result,) = self.work(create())
		self.assertEqual(result["status"], "done")
		self.assertEqual(self.tally.companies[COMPANY]["ledgers"]["sales"]["group"], "Direct Incomes")

	def test_reason_is_passed_on_and_others_go_ahead(self):
		bad = create("INV-1")
		bad["xml"] = bad["xml"].replace("-100.00", "-99.00")
		first, second = self.work(bad, create("INV-2"))
		self.assertEqual((first["status"], second["status"]), ("failed", "done"))
		self.assertIn("totals do not match", first["message"])

	def test_ledger_that_cannot_be_made(self):
		step = create()
		step["ledgers"]["Sales"] = ledger("Sales", "Nowhere")
		(result,) = self.work(step)
		self.assertEqual(result["status"], "failed")
		self.assertIn("Nowhere", result["message"])

	def test_line_breaks_after_the_voucher_was_made(self):
		self.tally.break_after = 1
		first, second = self.work(create("INV-1"), create("INV-2"))
		self.assertEqual((first["status"], second["status"]), ("unclear", "not tried"))
		self.assertEqual(len(self.tally.live()), 1)
		first, second = self.work(create("INV-1", look=True), create("INV-2"))
		self.assertEqual((first["status"], second["status"]), ("done", "done"))
		self.assertEqual(first["master_id"], "101")
		self.assertEqual(sorted(v["number"] for v in self.tally.live()), ["INV-1", "INV-2"])

	def test_line_breaks_before_the_voucher_was_made(self):
		self.tally.break_before = 1
		self.assertEqual(self.work(create())[0]["status"], "unclear")
		self.assertEqual(self.tally.live(), [])
		self.assertEqual(self.work(create(look=True))[0]["status"], "done")
		self.assertEqual(len(self.tally.live()), 1)

	def test_cancel(self):
		number = self.work(create())[0]["master_id"]
		self.assertEqual(self.work(cancel(master_id=number))[0]["status"], "done")
		self.assertEqual(self.tally.live(), [])
		# Asked again because the answer was lost.
		self.assertEqual(self.work(cancel(master_id=number, look=True))[0]["status"], "done")

	def test_cancel_finds_the_voucher_by_its_mark(self):
		self.work(create("INV-1"), create("INV-2"))
		self.assertEqual(self.work(cancel("INV-1"))[0]["status"], "done")
		self.assertEqual([v["number"] for v in self.tally.live()], ["INV-2"])

	def test_cancel_of_something_that_is_gone(self):
		self.assertEqual(self.work(cancel())[0]["status"], "failed")

	def test_new_version_is_not_mistaken_for_the_cancelled_one(self):
		number = self.work(create())[0]["master_id"]
		self.work(cancel(master_id=number))
		self.assertEqual(self.work(create(look=True))[0]["status"], "done")
		self.assertEqual(len(self.tally.live()), 1)

	def test_tally_is_off(self):
		self.tally.stop()
		self.agent.poll()
		heard = self.site.heard[-1]
		self.assertFalse(heard["ready"])
		self.assertIn("Is it running", heard["state"])

	def test_wrong_company_is_open(self):
		self.tally.companies["Other"] = self.tally.companies.pop(COMPANY)
		self.agent.poll()
		heard = self.site.heard[-1]
		self.assertFalse(heard["ready"])
		self.assertIn("Open now: Other", heard["state"])

	def test_company_closed_in_the_middle(self):
		self.site.answers.append({"work": [create()]})
		original = self.site.poll

		def poll(**data):
			answer = original(**data)
			self.tally.companies["Other"] = self.tally.companies.pop(COMPANY)
			return answer

		self.site.poll = poll
		self.agent.poll()
		self.assertEqual(self.agent.results[0]["status"], "failed")
		self.assertEqual(self.tally.live("Other"), [])

	def test_results_survive_a_site_that_is_down(self):
		self.work(create())
		self.site.answers.append(agent.SiteError("down"))
		with self.assertRaises(agent.SiteError):
			self.agent.poll()
		self.agent.poll()
		self.assertEqual(self.site.heard[-1]["results"][0]["status"], "done")

	def test_reads_vouchers(self):
		self.work(create())
		self.site.answers.append({"read": {"check": "C", "from": "2026-04-01", "to": "2026-04-07"}})
		self.agent.poll()
		(voucher,) = self.agent.found["vouchers"]
		self.assertEqual(voucher["narration"], "Tea [ERPNext INV-1 0123abcd]")
		self.assertEqual(voucher["master_id"], "101")
		self.assertEqual(voucher["lines"], [{"ledger": "चाय Shop ₹", "amount": 100.0}, {"ledger": "Sales", "amount": -100.0}])  # fmt: skip

	def test_openings(self):
		alter = message("All Masters", '<LEDGER NAME="Cash" ACTION="Alter"><NAME>Cash</NAME><OPENINGBALANCE>-5.00</OPENINGBALANCE></LEDGER>')  # fmt: skip
		self.site.answers.append(
			{"openings": {"Sales": {"create": ledger("Sales", "Sales Accounts")}, "Cash": {"alter": alter}}}
		)
		self.agent.poll()
		self.assertEqual(self.tally.balances(), {"Cash": 5.0})
		self.assertTrue(self.agent.openings_done)
		self.agent.poll()
		self.assertTrue(self.site.heard[-1]["openings_done"])
		self.assertFalse(self.agent.openings_done)

	def test_keeps_its_name(self):
		again = agent.Agent(self.site, self.agent.tally, self.folder.name)
		self.assertEqual(again.instance, self.agent.instance)


class ReadingTest(unittest.TestCase):
	def test_amounts(self):
		for text, value in (("-800.00", 800), ("1,29,377.00", -129377), ("-$10.00 @ ₹ 80/$ = -₹ 800.00", 800), ("$10.00 @ ₹ 80/$ = ₹ 800.00", -800), ("", 0), (None, 0)):  # fmt: skip
			self.assertEqual(agent.amount(text), value, text)

	def test_item_invoice(self):
		v = agent.read_xml(
			"<VOUCHER><LEDGERENTRIES.LIST><LEDGERNAME>A</LEDGERNAME><AMOUNT>-10.00</AMOUNT></LEDGERENTRIES.LIST>"
			"<ALLINVENTORYENTRIES.LIST><AMOUNT>10.00</AMOUNT><ACCOUNTINGALLOCATIONS.LIST><LEDGERNAME>Sales</LEDGERNAME>"
			"<AMOUNT>10.00</AMOUNT></ACCOUNTINGALLOCATIONS.LIST></ALLINVENTORYENTRIES.LIST></VOUCHER>"
		)
		self.assertEqual(
			agent.voucher_lines(v), [{"ledger": "A", "amount": 10.0}, {"ledger": "Sales", "amount": -10.0}]
		)

	def test_strange_answers(self):
		for text in ("", "Hello", "<A><B></A>", '<!DOCTYPE a [<!ENTITY b "c">]><A>&b;</A>'):
			with self.assertRaises(agent.TallyUnclear):
				agent.read_xml(text)

	def test_addresses(self):
		for site in ("http://erp.example.com", "ftp://x", "erp.example.com"):
			with self.assertRaises(ValueError):
				agent.Site(site, "a", "b")
		with self.assertRaises(ValueError):
			agent.Tally("tally.example.com:9000")
		self.assertEqual(agent.Tally("192.168.1.5").port, 9000)


if __name__ == "__main__":
	unittest.main()
