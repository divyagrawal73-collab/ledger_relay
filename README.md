# Ledger Relay

Send the books of ERPNext to TallyPrime, without typing anything twice.

> **Early version.** It is tested with real ERPNext documents against a stand-in for Tally, built from Tally's published XML examples. It has **not** been used with a real TallyPrime yet. **Do you have TallyPrime? [This test](docs/tally-test/README.md) takes ten minutes and needs no ERPNext.** Try it with a copy of your company first, and please [tell us](docs/support.md) how it went.

- **The same balances.** Vouchers are made from the ledger entries of ERPNext, so rounding, taxes, returns and stock entries arrive as they were booked.
- **Changes follow.** If a document is cancelled or booked again in ERPNext, its voucher in Tally is cancelled and replaced.
- **Never twice.** Each voucher carries a mark. If the connection breaks in the middle, Ledger Relay looks for that mark in Tally before it sends anything again.
- **You can check it.** *Compare with Tally* reads the vouchers of a period back and lists what is missing, changed or only in Tally. It can do that every day by itself and notify you when something new differs.
- **Closed books stay closed.** Nothing changes in Tally up to the day you set.
- **Your ledgers.** Map each account, customer and supplier to an existing ledger, or let Ledger Relay create it.

## How it works

1. Add a **Tally Connection** for each company.
2. Go through the **ledger names**.
3. Choose the way:
   - **Agent:** a small Python file on the computer with TallyPrime sends new vouchers by itself, every few minutes.
   - **File:** download a file and import it in Tally by hand. Your accountant can do that anywhere.

## What it does not do

- **GST returns.** Vouchers carry the tax amounts in the tax ledgers, but no HSN codes, GSTINs or e-invoice numbers. File your returns from ERPNext, for example with India Compliance.
- **Stock items.** Tally gets the value of the stock, not items and quantities.
- **Tally to ERPNext.** It goes one way only. What you enter in Tally stays there, and the comparison shows it.
- **Other currencies** arrive in the currency of the company.
- The **year-end closing** of ERPNext is left out, because Tally does that by itself.

## What it needs

- ERPNext 15 or 16
- TallyPrime. For the agent, also Python 3.8 or newer on the same computer or network.

## Security

- Each connection has its own key, which opens nothing else on your site. Downloading the agent again replaces it.
- The agent sends the key only to your site, only over HTTPS, and does not follow redirects. Plain HTTP works on a local network only.
- Your books go from your site to your computer. There is no server of ours in between.

## Help

[Guide](docs/guide.md) · [Support](docs/support.md) · [Privacy](docs/privacy.md) · [Terms](docs/terms.md)

## Tests

```bash
python3 -m unittest discover -s tests/agent          # the agent, needs only Python
bench --site test.localhost run-tests --app ledger_relay
```

## License

GPL-3.0. Tally and TallyPrime are trademarks of Tally Solutions. This app is not made or endorsed by them.
