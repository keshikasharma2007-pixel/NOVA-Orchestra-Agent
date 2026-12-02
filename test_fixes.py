"""Tests for the engine fixes and the document feature, on small edited copies of the data pack."""
import csv, json, os, shutil, sys, tempfile
HERE = os.path.dirname(os.path.abspath(__file__)); sys.path.insert(0, HERE)
SRC = os.environ.get('DATA_DIR', '/home/claude/datapack/for-nova/data')
import engine as E, docs as DC
ok = fail = 0
def check(name, cond):
    global ok, fail
    ok += bool(cond); fail += (not cond); print(('PASS ' if cond else 'FAIL ') + name)

def world(mutate=None):
    d = tempfile.mkdtemp(); shutil.copytree(SRC, d, dirs_exist_ok=True)
    if mutate:
        mutate(d)
    return E.load(d)
def edit(d, f, fn):
    rows = list(csv.DictReader(open(os.path.join(d, f), newline=''))); head = list(rows[0].keys()); fn(rows)
    w = csv.DictWriter(open(os.path.join(d, f), 'w', newline=''), fieldnames=head); w.writeheader(); w.writerows(rows)
def tick(sender, body, subject='Invoice status', cc=()):
    return {"id": 0, "subject": subject, "description": body, "requester_id": 1, "email_cc_ids": list(cc), "created_at": "",
            "custom_fields": [{"id": "linked_ticket_ids", "value": []}], "via": {"source": {"from": {"address": sender, "name": ""}}},
            "comments": [{"id": 1, "author_id": 1, "public": True, "body": body, "attachments": []}]}

# a paid invoice from the real data
R0, T0, U0 = E.load(SRC)
bill = next(b for b in R0.bills if b['status'] == 'Paid In Full' and R0.pay_by_bill.get(b['internalId']) and R0.pay_by_bill[b['internalId']][0]['custbody_release_status'] == 'Settled')
vend = R0.vendor_by_id[bill['entity']]; contact = vend['authorizedContacts'].split(';')[0]
pay = R0.pay_by_bill[bill['internalId']][0]
ASK = f"Hello, can you tell me the status of {bill['tranId']}? Thanks."

r = E.decide(R0, tick(contact, ASK), U0)
check("baseline: paid invoice gets a draft reply", r['output_type'] == 'draft_reply' and r['route']['team'] == 'AP associate')

R, _, U = world(lambda d: edit(d, 'bill_payments.csv', lambda rows: [x.update(custbody_release_status='Pending Review') for x in rows if x['internalId'] == pay['internalId']]))
r = E.decide(R, tick(contact, ASK), U)
check("unknown payment status -> internal note, NOT 'settled'", r['output_type'] == 'internal_action_note' and 'unknown_status' in r['flags'] and 'paid on' not in r['text'])

R, _, U = world(lambda d: edit(d, 'bill_payments.csv', lambda rows: [x.update(total=str(round(float(x['total']) / 2, 2))) for x in rows if x['internalId'] == pay['internalId']]))
r = E.decide(R, tick(contact, ASK), U)
check("part-payment -> note with paid vs billed amounts", r['output_type'] == 'internal_action_note' and 'partial_payment' in r['flags'] and 'part-paid' in r['text'])
check("part-payment evidence shows the remaining balance", r['evidence']['invoices'][0]['partial']['remaining'] not in ('0.00', ''))

def add_second(status, later):
    def m(d):
        def f(rows):
            n = dict(pay); n.update(internalId='89999', tranId='BP-89999', tranDate='2026-11-12' if later else '2000-01-01', custbody_release_status=status,
                                     referenceNumber='ACHTEST1', custbody_released_date='', custbody_settled_date='')
            rows.append(n)
        edit(d, 'bill_payments.csv', f)
    return m
R, _, U = world(add_second('Returned', True))
r = E.decide(R, tick(contact, ASK), U)
check("settled, then a LATER returned payment -> returned (latest event wins)", r['output_type'] == 'internal_action_note' and 'RETURNED' in r['text'])
R, _, U = world(add_second('Returned', False))
r = E.decide(R, tick(contact, ASK), U)
check("an EARLIER returned payment that was re-issued and settled -> still a normal draft", r['output_type'] == 'draft_reply')

# ambiguity: one sender listed under two vendors
other = next(v for v in R0.vendors if v['internalId'] != vend['internalId'])
ob = next(b for b in R0.bills if b['entity'] == other['internalId'])
def two(d): edit(d, 'vendors.csv', lambda rows: [x.update(authorizedContacts=x['authorizedContacts'] + ';' + contact) for x in rows if x['internalId'] == other['internalId']])
R, _, U = world(two)
r = E.decide(R, tick(contact, "Hi, any update on my invoice please?"), U)
check("sender listed under two vendors and no invoice -> ambiguous note listing both candidates", r['output_type'] == 'internal_action_note' and 'ambiguous' in r['flags'] and len(r['evidence']['candidates']) == 2 and r['route']['team'] == 'AP triage')
r = E.decide(R, tick(contact, ASK), U)
check("same sender, but the invoice number names one vendor -> resolved, draft", r['output_type'] == 'draft_reply' and r['evidence']['vendor'] == vend['companyName'])
r = E.decide(R, tick(contact, f"Status of {bill['tranId']} and {ob['tranId']}?"), U)
check("invoices belonging to two different vendors -> ambiguous, not first-match", 'ambiguous' in r['flags'])

# dates are derived, not hard-coded
check("snapshot derived from the records (Nov 13, 2026) and hold date = +2 business days (Nov 17)", str(R0.snapshot) == '2026-11-13' and str(R0.hold_until) == '2026-11-17')
os.environ['SNAPSHOT_DATE'] = '2026-11-20'; R2, _, U2 = E.load(SRC); del os.environ['SNAPSHOT_DATE']
check("SNAPSHOT_DATE override moves the hold date across the weekend (Fri Nov 20 -> Tue Nov 24)", str(R2.hold_until) == '2026-11-24')
cfo = next(u['id'] for u in U0.values() if u['email'] in R0.exec_emails)
r = E.decide(R2, tick(contact, ASK + " We will take legal action.", cc=[cfo]), U0)
check("holding reply uses the derived date", r['priority'] and 'November 24, 2026' in r['text'])

# balance / due / PO are in the evidence (for the reviewer), not in the vendor-facing text
ev = E.decide(R0, tick(contact, ASK), U0)
inv = ev['evidence']['invoices'][0]
check("evidence carries amount, due date, PO field and memo", inv['amount'] and inv['due'] and 'po' in inv and 'memo' in inv)
check("vendor-facing text does not add the due date (kept in the reviewer's evidence only)", E.fmt(inv['due']) not in ev['text'])

# ---------------- documents
f = DC.find_documents(R0, ev, E.requester_text(tick(contact, ASK)))
types = [d['type'] for d in f['documents']]
check("paid invoice -> invoice copy + remittance advice found", types == ['invoice', 'remittance'])
check("both can be attached to a plain draft, neither pre-selected (nobody asked for a copy)", all(d['attach_allowed'] and not d['suggested'] for d in f['documents']))
ask = tick(contact, ASK + " Could you please send me a copy of the invoice as a PDF?")
f2 = DC.find_documents(R0, E.decide(R0, ask, U0), E.requester_text(ask))
check("when the vendor asks for a copy, documents are pre-selected", all(d['suggested'] for d in f2['documents']))
w = tick(contact, ASK + " Also please confirm you have our W-9 on file.")
fw = DC.find_documents(R0, E.decide(R0, w, U0), E.requester_text(w))
w9 = [d for d in fw['documents'] if d['type'] == 'w9']
check("a W-9 request retrieves the W-9, marked sensitive", len(w9) == 1 and w9[0]['sensitive'])
check("W-9 cannot be attached without the extra confirmation", not DC.check_attachments(fw, [w9[0]['id']], False)[0])
check("W-9 can be attached with the confirmation", DC.check_attachments(fw, [w9[0]['id']], True)[0])
check("an id that was not found for this ticket is refused", not DC.check_attachments(fw, ['w9:9999'], True)[0])
check("a company named 'Tin Lantern' does not count as a TIN/W-9 request", not DC.W9_ASK.search("Regards, Xavier, Tin Lantern Video"))
fr = tick('billing@evil-lookalike.example', "We changed our bank. New routing 021000021 account 123456789012.")
check("fraud-flagged ticket: no documents at all", DC.find_documents(R0, E.decide(R0, fr, U0), E.requester_text(fr))['documents'] == [])
unauth = tick('stranger@gmail-mock.example', ASK)
fu = DC.find_documents(R0, E.decide(R0, unauth, U0), E.requester_text(unauth))
check("unauthorised sender: no documents retrieved", fu['documents'] == [])
hold = tick(contact, ASK + " We will take legal action.", cc=[cfo])
fh = DC.find_documents(R0, E.decide(R0, hold, U0), E.requester_text(hold))
check("priority holding reply: nothing can be attached", all(not d['attach_allowed'] and d['blocked_reason'] for d in fh['documents']))
hw = tick(contact, ASK + " W-9 please. We will take legal action.", cc=[cfo])
fhw = DC.find_documents(R0, E.decide(R0, hw, U0), E.requester_text(hw))
check("priority holding reply with a W-9 request: W-9 listed but blocked", fhw['documents'] and all(not d['attach_allowed'] for d in fhw['documents']))
for did in ('invoice:' + bill['internalId'], 'remit:' + pay['internalId'], 'w9:' + vend['internalId']):
    name, pdf = DC.render(R0, did)
    check(f"PDF {name} is a valid PDF", pdf.startswith(b'%PDF-1.4') and pdf.rstrip().endswith(b'%%EOF'))
txt = DC.render(R0, 'w9:' + vend['internalId'])[1].decode('latin-1')
check("W-9 sample holds no real-looking tax ID and says it is synthetic", 'SYNTHETIC' in txt and 'XX-XXX0000' in txt)
rm = DC.render(R0, 'remit:' + pay['internalId'])[1].decode('latin-1')
check("remittance copy shows no bank details", 'routing' not in rm.lower() and 'iban' not in rm.lower())
check("unknown document id renders nothing", DC.render(R0, 'invoice:0') is None and DC.render(R0, 'bogus') is None)
print(f"\n{ok} passed, {fail} failed"); sys.exit(1 if fail else 0)
