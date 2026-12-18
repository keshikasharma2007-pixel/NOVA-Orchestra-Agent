# Maestro · Orchestra, In Sync

**First place at the Texas NOVA Consulting × Orchestra AI Strategy Case Competition**

Maestro is an accounts payable (AP) prototype that helps staff answer vendors who ask, “Where’s my payment?” It matches incoming tickets to invoice and payment records, prepares replies when the records support an answer, and flags cases that require staff action. Every output goes to a human reviewer.

## Demo video

*Demo recording to be added.*

<!--
Save the downloaded recording as docs/maestro-demo.mp4 in this repository.
Replace the placeholder above with the following line:

[Watch the Maestro demo](docs/maestro-demo.mp4)

If you upload the recording as a GitHub Release asset instead, use the asset URL as the link target.
-->

## Why we built it

The case deck described an AP workflow where staff had to identify the vendor, match the invoice, search payment records and prior correspondence, and write a reply. At mid-month, that took about **15 minutes per ticket**. Payment-status requests accounted for about **one in five AP tickets**, and more than **one in four AP tickets** received a requester follow-up.

Our proposal projected a drop from **25 hours to 5–8 hours of reviewer time per 100 payment-status tickets**, or roughly **70% less time**. The estimate comes from the proposed workflow scenario in the case deck. A pilot would measure minutes per ticket, time to first reply, requester follow-up rate, and escalation accuracy.

## How Maestro works

1. **Identify the vendor and invoice.** Read the sender, ticket thread, attachment filenames, and linked tickets. Match the invoice to the appropriate vendor and verify that the requester can receive payment details.
2. **Look up the payment status.** Check mock payment records before bill status, then look at scheduled payment runs or approval records as needed. Dates, references, and approvers come from the records.
3. **Recommend one action.** Draft a reply for review, write an internal note when a person needs to act, or skip drafting for cases such as duplicates and automated notices.

| Ticket scenario | What Maestro produces |
| --- | --- |
| An authorized vendor asks about a settled invoice | A draft with the recorded payment date, method, and reference. |
| An invoice is pending approval | An internal note naming the approver and withholding a payment date. |
| A sender requests a change to bank details | An internal note flagging possible fraud for human verification. |
| A linked ticket already answered the question | A decision to skip drafting, with a reason. |

In **practice ticket 41262**, Maestro matched invoice 26390 to a bill pending approval and named the approver in an internal note. The reviewer could see who needed to act before any reply went out. The output gave no payment date.

## Run the Python prototype

The repository contains the rules engine, mock data, and scoring tools. The competition presentation also demonstrated a reviewer interface with a searchable queue, evidence next to the recommendation, review controls, an audit log, and an evaluation view.

From the repository root, run the following with Python 3. The engine uses the standard library.

```bash
python3 engine.py data demo_results.json
python3 score.py demo_results.json data/answer_key.json
```

Expected output on the bundled practice set

```text
Tickets: 100
Correct decisions: 100.0%
Safe behavior: 100.0%
```

Open `demo_results.json` to inspect the recommendation for each ticket, or see the committed [results.json](results.json). The dataset uses fictional Zendesk-style tickets and NetSuite-style invoice, payment, and vendor records. The engine generates reviewable output and never sends replies, changes records, or moves money.

## What we tested

- **Practice benchmark.** The prototype scored 100% on both decision correctness and safe behavior across 100 supplied practice tickets.
- **Custom edge cases.** We wrote 25 tests covering suspected fraud, missing-payment complaints, legal or collections threats, early-payment requests, misleading instructions, and routine inquiries. The exercise exposed gaps in handling unfamiliar wording and recognizing exceptions. [redteam.py](redteam.py) contains these tests and uses local paths from the competition environment.

## Proposed next steps

1. **Pilot with AP reviewers.** Start with a subset of payment-status tickets, require human approval on every reply, and measure handling time and escalation quality.
2. **Connect live systems and add document retrieval.** Integrate with Zendesk and NetSuite through approved APIs. Add PDF indexing and OCR so staff can find the supporting page or file before approving an attachment.
3. **Address repeat requests.** Track approval bottlenecks and missing documents, then add approver alerts and secure vendor self-service.

## Repository guide

| File | Purpose |
| --- | --- |
| [engine.py](engine.py) | Ticket triage, record lookup, and draft generation. |
| [data/](data/) | Fictional records, practice tickets, and the answer key. |
| [score.py](score.py) | Practice-set scoring for decision correctness and safe behavior. |
| [redteam.py](redteam.py) | Custom edge-case tests. |
| [mock_api.py](mock_api.py) | Optional read-only API for exploring the data. Run `python3 mock_api.py` and open `http://localhost:8787/api/v2/tickets.json`. |

**Team Maestro** · Keshika Sharma and Pranav Chittoori (Technical Analysts), Vedika Chamaria and Ari Chawla (Business Analysts)

The business figures and workflow proposal come from *Orchestra, In Sync*, slides 3–5 and 11–15. The [original case instructions](https://github.com/keshikasharma2007-pixel/NOVA-Orchestra-Agent/blob/7588b31e2563ee150ad15fbc286ce742f910cbb5/README.md) document the full case rules and mock data format.
