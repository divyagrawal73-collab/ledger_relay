# Ledger Relay: guide

## Before you start

- **Back up the company in Tally**, or better, start with a copy.
- In Tally, set the voucher types to **manual numbering**. Vouchers then keep the numbers of ERPNext.
- Choose the first day. It should be the first day of a financial year.

## Set up

1. Add a **Tally Connection**: your company, its name exactly as Tally shows it, and the first day. Save.
2. **With the agent:** press *Download the agent* on the computer with Tally, unpack it and follow its README.txt. The page turns *Online* within a minute and says whether Tally answers.
   **With files:** set *Way* to *File*.
3. Press **Ledger names**. Every account, customer and supplier that was used is listed with a name and a group for Tally. With the agent you can pick from the ledgers Tally has. An existing ledger is used as it is, and a missing one is created.
4. Tick **Send vouchers** and save. New and changed vouchers go to Tally every few minutes while the agent and Tally are running. *Look for changes now* does not wait.
   With files, press *Download for Tally*, then import first the ledgers, then the vouchers. Import each file once.
5. Press **Compare with Tally** to see that both sides agree.
6. If you like, tick **Compare every day**. Each day Ledger Relay then compares the last 31 days, up to yesterday, as soon as the agent and Tally are running. Accounts managers get a notification in ERPNext when something new differs, for example because somebody changed or deleted a voucher in Tally. For older months, use *Compare with Tally*.

The agent has to be running, and it does not start with the computer by itself. What was entered in the meantime is sent when it is back.

## Opening balances

Tick *Send opening balances* only for a **new, empty** company in Tally. They are sent once, before the first voucher. In a company with books of its own, leave this off.

## Which voucher type?

| In ERPNext | In Tally |
|---|---|
| Sales Invoice, return | Sales, Credit Note |
| Purchase Invoice, return | Purchase, Debit Note |
| Money comes in, goes out | Receipt, Payment |
| Between cash and bank | Contra |
| Everything else, also the value of stock | Journal |

If the company has its own voucher types, enter their names under *Voucher types*.

## After the books are handed over

Set **Closed until** to the last finished day. Later changes to that time are *held back* and listed, so you can talk to your accountant first.

## When something is not in Tally

Open **Vouchers** and filter by *Failed*. The message comes from Tally.

| What you see | What to do |
|---|---|
| Ledger does not exist | Correct the ledger name, then press *Send again*. |
| Voucher does not exist | Somebody deleted it in Tally. Press *It is gone from Tally*. |
| Somebody deleted a voucher, or a file was never imported | Select the vouchers and choose *They are gone from Tally*. What ERPNext still has is sent again. |
| Debit and credit differ | The entries in ERPNext do not balance. Correct the document there. |
| Held | The day is in the closed time. |
| Offline | Start the agent. The last lines of `agent.log` say what is wrong. |
| Tally does not answer | Open TallyPrime and the company, and check the port (9000) in its connectivity settings. |

If you change a ledger name later, vouchers that were sent before keep the old ledger.
