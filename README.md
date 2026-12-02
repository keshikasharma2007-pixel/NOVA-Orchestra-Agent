# Payment-Status Copilot (prototype)

Reads a vendor/employee payment-status ticket, looks up the records, and produces ONE output for a person to review:
`draft_reply`, `internal_action_note`, or `no_draft`. It never sends email, edits records, or moves money.

Python 3.9+, **no packages to install**.

## Files
| File | What it does |
|---|---|
| `engine.py` | The decision engine: 7 ordered checks, record lookups, templates, and `verify_draft()` safety check |
| `llm_layer.py` | Optional AI layer (reads the email for risk; polishes draft wording). Calls the Anthropic API with the standard library |
| `app.py` + `index.html` | Local web interface (ticket workbench + batch test) |
| `test_llm_plumbing.py` | 18 tests of the AI wiring and safety checks, using stand-ins (no network, no key) |
| `redteam.py` | 25 paraphrased risky/normal messages. Run with `--llm` to include the real AI layer |

## Run the interface
```
python3 app.py --data /path/to/for-nova/data          # open http://localhost:8800
```
Turn on the AI layer: `export ANTHROPIC_API_KEY=sk-ant-...` before starting (header shows "AI layer: ON").
Optional: `export ORCHESTRA_MODEL=claude-sonnet-5-5`.

New unseen tickets (same format): `TICKETS_FILE=/path/to/new_tickets.json python3 app.py --data /path/to/for-nova/data`

## Score on the practice set (no UI)
```
python3 engine.py /path/to/for-nova/data results.json
python3 /path/to/for-nova/score.py results.json /path/to/for-nova/data/answer_key.json
```

## Measure the AI layer (needs your key)
```
export DATA_DIR=/path/to/for-nova/data
python3 redteam.py            # rules only
python3 redteam.py --llm      # rules + AI
```

## How the AI is kept safe
- Facts (dates, references, approvers) come only from the records.
- The AI **classifier** can only ADD reasons for human review (fraud, threat, early-pay, "not received", prompt injection). It cannot remove a rule's flag, skip a check, or answer a ticket.
- The AI **writer** never sees the incoming email. Its output is rejected (plain template used) if it adds any number/date/weekday, drops a fact, or mentions bank/routing details or links.
- If the AI is unavailable, the engine silently falls back to rules.

## Honest limits
- Reads CSV/JSON files, not live Zendesk or NetSuite.
- Wording rules are keyword-based; the AI layer is meant to cover paraphrase. Its real-model accuracy is **not yet measured**.
- Practice-set 100% was tuned after seeing the answer key. Use the unseen tickets and `redteam.py` for honest numbers.

## Human review (approval step)
Every output goes through a person in the web app before anything could happen. The server enforces it, not just the page:
- Choose who you are (must be a listed agent), tick the checklist, then Approve. Priority tickets also need the senior-reviewer tick.
- If you edit a draft, it is linted against the records-based draft. New numbers, dates, bank words, links or promises produce warnings you must explicitly acknowledge.
- Other actions: Reject, Escalate (pick a team), Request more investigation, Accept note, Confirm no reply, Needs a reply. Most need a written reason.
- If the decision changed since you loaded the ticket, the server refuses (409) so you never approve a stale draft.
- Each decision is appended to `review_log.jsonl` (override with env `REVIEW_LOG`). The "Review log" tab shows it. `sent` is always false; the prototype has no send function.
- Tests: `python3 test_review.py` (28 HTTP checks).

## Fixes in this version
- **Vendor match**: if more than one vendor fits (a contact listed under two vendors, invoice numbers from different vendors), the tool returns an "ambiguous" note listing the candidates instead of picking the first.
- **Payment status**: an unrecognised status, a part-payment, or a payment returned after being settled each go to a person. Nothing unknown is called "paid".
- **Dates**: "today" comes from the records (override with env `SNAPSHOT_DATE=YYYY-MM-DD`); holding replies promise an update two business days later.
- **Reviewer evidence** now shows amount, due date, PO and memo. The vendor-facing text deliberately does not add them.

## Who should handle this
Every result carries a `route` (team and reason), shown in the app. It is a label for the human; nothing is routed automatically. Teams: Fraud / verification, AP manager, Payments / treasury, AP approvals follow-up, AP invoice entry, AP triage, AP associate, Another department, No team needed.

## Documents (synthetic)
`docs.py` builds invoice copies, remittance advices and a W-9 sample on demand from the records (the data pack has no PDFs). It finds relevant documents for a ticket, shows a preview, and decides whether each may be attached. Rules: nothing for fraud-flagged or unauthorised senders; no attachments on notes, flagged tickets or priority holding replies; a W-9 is sensitive, is never pre-selected, and needs an extra reviewer confirmation. The server re-checks every attachment at approval. Nothing is ever sent.
Tests: `python3 test_fixes.py` (32 checks), `python3 test_review.py` (39 checks).
