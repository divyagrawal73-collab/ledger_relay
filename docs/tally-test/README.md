# Test with your TallyPrime, in ten minutes

Nobody has tried Ledger Relay with a real TallyPrime yet. These three small files are written by the same code as the real ones. You do not need ERPNext for this test, and no real data is in it.

**[Download tally-test.zip](https://github.com/divyagrawal73-collab/ledger_relay/raw/main/docs/tally-test/tally-test.zip)** and unpack it.

1. In TallyPrime, create a new company named exactly `Ledger Relay Test`, with the financial year from 1 April 2026 and without GST. Use this empty company only, never one with real books.
2. Set the voucher types Sales, Purchase, Credit Note, Debit Note, Receipt, Payment, Contra and Journal to **manual numbering**.
3. *Import > Masters*: `1-ledgers.xml`. It makes 11 ledgers.
4. *Import > Transactions*: `2-vouchers.xml`. It makes 9 vouchers, all on the 1st or 2nd of May and June 2026.
5. *Import > Transactions*: `3-cancel.xml`. It cancels the sale `ACC-SINV-2026-00002`.
6. Open the trial balance up to 30 June 2026. It should say:

| Ledger | Balance |
|---|---|
| Ada & Sons (Pune) | 62.50 Dr |
| Cash | 200.00 Dr |
| HDFC Bank 0042 | 210.00 Dr |
| Input CGST 9% | 45.00 Dr |
| Input SGST 9% | 45.00 Dr |
| Müller Tea Garden | 149.75 Cr |
| Office Rent | 150.00 Dr |
| Output CGST 9% | 81.04 Cr |
| Output SGST 9% | 81.04 Cr |
| Purchase of Tea | 500.00 Dr |
| Round Off | 0.25 Cr |
| Sales of Tea | 900.42 Cr |

If step 5 did not work, *Ada & Sons (Pune)* has 652.50 Dr instead. That is worth knowing too.

## Tell us

[Open an issue](https://github.com/divyagrawal73-collab/ledger_relay/issues/new) with the version of TallyPrime and what happened at steps 3 to 6. If something failed, the message from Tally helps most. Newer versions list it under *Import > Exceptions*, older ones write it to `tally.imp` in the folder of TallyPrime. "All fine" is just as useful.

Afterwards, delete the company in Tally.
