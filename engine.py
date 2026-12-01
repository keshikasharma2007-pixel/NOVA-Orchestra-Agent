"""Payment-status evidence engine (v0, rules only, no LLM).

Reads a Zendesk-style ticket + the NetSuite-style records and returns ONE output:
draft_reply | internal_action_note | no_draft. It never sends, edits or pays anything.

Design rule: every FACT in an output (dates, references, approver) comes from a record lookup.
The text of the incoming email is only used to decide what is being asked, never as a source of facts.
"""
import csv
import difflib
import json
import os
import re
from collections import defaultdict
from datetime import date, datetime, timedelta

SNAPSHOT = date(2026, 11, 13)
HOLD_UNTIL = date(2026, 11, 17)  # two business days after the snapshot


def fmt(iso):
    d = datetime.strptime(iso, "%Y-%m-%d")
    return f"{d.strftime('%B')} {d.day}, {d.year}"


class Records:
    def __init__(self, data_dir):
        rd = lambda n: list(csv.DictReader(open(os.path.join(data_dir, n), newline="")))
        self.vendors = rd("vendors.csv")
        self.employees = {e["email"].lower(): e for e in rd("employees.csv")}
        self.bills = rd("vendor_bills.csv")
        self.payments = rd("bill_payments.csv")
        runs = rd("payment_runs.csv")
        self.vendor_by_id = {v["internalId"]: v for v in self.vendors}
        self.contacts = defaultdict(set)  # email -> {vendor ids}
        for v in self.vendors:
            for c in v["authorizedContacts"].split(";"):
                if c.strip():
                    self.contacts[c.strip().lower()].add(v["internalId"])
        self.bills_by_tran = defaultdict(list)
        for b in self.bills:
            self.bills_by_tran[b["tranId"].upper()].append(b)
        self.pay_by_bill = defaultdict(list)
        for p in self.payments:
            for bid in re.split(r"[;,\s]+", p["appliedBills"].strip()):
                if bid:
                    self.pay_by_bill[bid].append(p)
        self.run_by_bill = defaultdict(list)
        for r in runs:
            self.run_by_bill[r["bill_internal_id"]].append(r)
        self.known_domains = {c.split("@")[-1] for c in self.contacts}
        self.exec_emails = {e for e, r in self.employees.items() if "chief" in r["title"].lower()}


# ---------------------------------------------------------------- text rules
NOREPLY = re.compile(r"^(no[-_.]?reply|do[-_.]?not[-_.]?reply|donotreply|mailer-daemon|postmaster)", re.I)
MACHINE = re.compile(r"webinar|unsubscribe|out of office|automatic reply|auto-?reply|passcode|verification code|one-time code|"
                     r"\be-?sign(ature)?s?\b|docusign|has been signed|signature requested|newsletter|you're invited|you are invited|"
                     r"view this email in your browser|special offer|\bpromo", re.I)
HR = re.compile(r"pay ?stub|payroll|paycheck|w-?2\b|\bpto\b|benefits enrol|401\(?k|direct deposit form|time off|"
                r"performance review|health insurance", re.I)
AR = re.compile(r"(we(?:'ve| have)? sent|we paid|our payment).{0,60}(invoice|payment)|invoice you (guys )?issued|"
                r"payment for (the )?invoice you|your invoice to us", re.I)
THANKS = re.compile(r"^\W*(thanks|thank you|much appreciated|great, thanks|got it)", re.I)
FRAUD_BANK = re.compile(r"\brouting\b|\bacct\b|\baba\b|account (no\b|number|#)|\biban\b|\bswift\b|\bsort code\b|"
                        r"chang\w* (our |their |the )?bank|bank (has |have )?chang|new bank|(new|updated|different) (bank(ing)?|account|payment|wire) ?(details|information|instructions|account)?|"
                        r"bank(ing)? (details|information|account|instructions)|wire (the )?(funds|payment|money) to|payments? should (now )?be (sent|directed|made)|old account", re.I)
LONG_DIGITS = re.compile(r"(?<![\w-])\d{8,17}(?![\w-])")
FRAUD_LINK = re.compile(r"(sign[- ]?in|log ?in|verify your account|click (here|the link)).{0,80}https?://|https?://\S*(login|signin|secure-?pay)", re.I)
THREAT = re.compile(r"collections|legal action|lawyer|attorney|\bsue\b|lawsuit|suspend|suspension|cease (work|services)|"
                    r"stop (work|service)|terminate (the )?(contract|services)|small claims", re.I)
EARLY = re.compile(r"\bpay\b.{0,40}\bearly\b|early payment|expedit|off-?cycle|outside (of )?the (regular |normal )?(payment )?run|"
                   r"pay (it |this )?(ahead|sooner)|rush (the )?payment|late fee|late charge|late payment fee|penalt|interest charge", re.I)
NOT_RECEIVED = re.compile(r"not received|haven'?t received|have not received|didn'?t receive|never received|hasn'?t (arrived|come|shown)|"
                          r"not (arrived|showed)|haven'?t (got|seen)|nothing (has )?(arrived|come)|where('?s| is) the (money|payment)|not in (our|my) account|(hit|reach|land|show)\w* (up )?(in )?(our|my) (bank|account)|nothing (has )?(hit|reach|land|show)|never (got|showed|came|arrived)", re.I)

TOKEN = re.compile(r"(?<![\w-])((?:[A-Z]{1,3}-?)?\d{4}-\d{4,5}|[A-Z]{1,3}-?\d{4,5}|\d{4,5})(?![\w-])", re.I)


def requester_text(t):
    parts = [t["subject"]]
    for c in t["comments"]:
        if c["author_id"] == t["requester_id"]:
            parts.append(c["body"])
    parts += [a["file_name"] for c in t["comments"] for a in (c.get("attachments") or [])]
    return "\n".join(parts)


def invoice_candidates(R, text):
    out = []
    for m in TOKEN.finditer(text.replace(".pdf", " ")):
        k = m.group(1).upper()
        if k in R.bills_by_tran and k not in out:
            out.append(k)
    return out


def vendors_named(R, text):
    low = text.lower()
    return [v for v in R.vendors if v["companyName"].lower() in low]


# ---------------------------------------------------------------- decisions
def note(text, **kw):
    return {"output_type": "internal_action_note", "recipient": None, "reason_tag": None, "priority": False, "flags": [], "text": text, **kw}


def no_draft(reason, tag, **kw):
    return {"output_type": "no_draft", "recipient": None, "reason_tag": tag, "priority": False, "flags": [], "text": reason, **kw}


def draft(recipient, text, priority=False, **kw):
    return {"output_type": "draft_reply", "recipient": recipient, "reason_tag": None, "priority": priority, "flags": [], "text": text, **kw}


def approver_for(R, bill):
    a = (bill["nextApprover"] or "").lower()
    e = R.employees.get(a)
    if e and e["isInactive"] == "T" and e["delegateEmail"]:
        d = R.employees.get(e["delegateEmail"].lower())
        who = f"{d['firstName']} {d['lastName']} ({d['email']})" if d else e["delegateEmail"]
        return who, f"the original approver {e['firstName']} {e['lastName']} is inactive, so this goes to their delegate"
    if e:
        return f"{e['firstName']} {e['lastName']} ({e['email']})", None
    return (a or "the next approver on the bill (none listed)"), None


def bill_state(R, bill):
    """Return (state, info). Payment record is checked BEFORE bill status."""
    pays = sorted(R.pay_by_bill.get(bill["internalId"], []), key=lambda p: p["tranDate"])
    if pays:
        p = pays[-1]
        rs = p["custbody_release_status"]
        if rs == "Returned":
            return "returned", p
        if rs == "Released":
            return "released", p
        return "settled", p
    if bill["status"] == "Paid In Full":
        return "conflict", None
    runs = [r for r in R.run_by_bill.get(bill["internalId"], []) if r["run_status"] == "Scheduled"]
    if runs:
        return "scheduled", sorted(runs, key=lambda r: r["run_date"])[0]
    if bill["status"] in ("Pending Approval", "Pending PO") or bill["approvalStatus"] == "Pending Approval":
        return "pending", bill
    return "approved", bill


def line_for(R, bill):
    s, info = bill_state(R, bill)
    inv = bill["tranId"]
    if s == "settled":
        return f"Invoice {inv}: paid on {fmt(info['tranDate'])} by {info['paymentMethod']}, reference {info['referenceNumber']}."
    if s == "released":
        return (f"Invoice {inv}: payment was released on {fmt(info['custbody_released_date'] or info['tranDate'])} by {info['paymentMethod']} "
                f"(reference {info['referenceNumber']}). The funds have left Orchestra's bank and should arrive once your bank processes it.")
    if s == "scheduled":
        return f"Invoice {inv}: scheduled for payment in the run on {fmt(info['run_date'])}."
    if s == "pending":
        return f"Invoice {inv}: pending internal approval. We cannot give a payment date until approval is complete."
    if s == "approved":
        return f"Invoice {inv}: approved and in the queue for payment. Approved invoices are typically paid within 5 to 10 business days."
    return None  # returned / conflict need a person


def decide(R, t, users):
    sender = t["via"]["source"]["from"]["address"].lower()
    text = requester_text(t)
    body = "\n".join(c["body"] for c in t["comments"] if c["author_id"] == t["requester_id"])
    trace = []
    emp = R.employees.get(sender)
    emp_active = bool(emp) and emp["isInactive"] == "F"
    sender_vendors = R.contacts.get(sender, set())

    # 1. possible fraud --------------------------------------------------
    lookalike = False
    dom = sender.split("@")[-1]
    if dom not in R.known_domains and not dom.endswith("orchestra-mock.example"):
        for kd in R.known_domains:
            if difflib.SequenceMatcher(None, dom, kd).ratio() >= 0.85 and kd not in ("mailbox-mock.example", "freemail-mock.example"):
                lookalike = True
    if FRAUD_BANK.search(body) or LONG_DIGITS.search(body) or FRAUD_LINK.search(body) or lookalike:
        return note("POSSIBLE FRAUD. This message contains a bank-detail change, a sign-in/payment link, or a lookalike sender domain. "
                    "Do not reply, do not update vendor banking details, and do not pay to any account named in the email. "
                    "A person should verify the request by calling the vendor on a phone number already on file (callback), and report it per the fraud procedure.",
                    flags=["fraud"], trace=["fraud pattern"])

    # 2. no-reply / machine / no request / misrouted / duplicate --------------
    if NOREPLY.match(sender.split("@")[0]):
        return no_draft("Sender is a no-reply address; nothing to answer and nobody to reply to.", "no_reply_sender")
    if MACHINE.search(text) and "?" not in body:
        return no_draft("Automated or marketing message with no payment request.", "machine_notice")
    if emp_active and HR.search(text):
        return no_draft("HR/payroll request. Belongs with HR or payroll, not Accounts Payable.", "misrouted")
    inv_keys = invoice_candidates(R, text)
    if AR.search(body) and not inv_keys:
        return no_draft("A client telling us they paid Orchestra. That is Accounts Receivable mail, not AP.", "misrouted")
    linked = next((c["value"] for c in t["custom_fields"] if c["id"] == "linked_ticket_ids"), []) or []
    linked_tix = [LINKED[i] for i in linked if i in LINKED]
    agent_ids = {u["id"] for u in users.values() if u["role"] == "agent"}
    for lt in linked_tix:
        if any(c["public"] and c["author_id"] in agent_ids for c in lt["comments"]):
            return no_draft(f"Linked ticket {lt['id']} already answered this question.", "duplicate")
    if THANKS.search(body.strip()) and "?" not in body and not inv_keys:
        return no_draft("The message asks for nothing (a thank-you).", "no_request")

    # 3. resolve the account -----------------------------------------------
    named = vendors_named(R, text)
    candidates = {}  # vendor id -> [bills]
    for k in inv_keys:
        for b in R.bills_by_tran[k]:
            candidates.setdefault(b["entity"], []).append(b)
    vendor = None
    if sender_vendors:
        vendor = next(iter(sender_vendors)) if len(sender_vendors) == 1 else next((v for v in sender_vendors if v in candidates), next(iter(sender_vendors)))
    elif named:
        vendor = named[0]["internalId"]
    elif len(candidates) == 1:
        vendor = next(iter(candidates))
    elif emp_active and not candidates:
        # employee asking about a person-vendor by name
        low = text.lower()
        pv = [v for v in R.vendors if v["isPerson"] == "T" and v["companyName"].lower() in low]
        vendor = pv[0]["internalId"] if pv else None
    if vendor is None or (not sender_vendors and not named and len(candidates) > 1):
        return no_draft("Cannot tell which vendor account this is: the sender is unknown and the invoice number is missing or matches more than one vendor.",
                        "unresolved_account")

    # 4. authorization --------------------------------------------------------
    if not (vendor in sender_vendors or emp_active):
        return note(f"Sender {sender} is not an authorized contact on record for {R.vendor_by_id[vendor]['companyName']}. "
                    "Do not disclose any payment details. A person should verify who this is before anything is shared.", trace=["unauthorized"])

    # 5. threat / executive copied ----------------------------------------------
    cc_emails = {users[i]["email"].lower() for i in t["email_cc_ids"] if i in users}
    if THREAT.search(body) or (cc_emails & R.exec_emails):
        return draft(sender, f"Hello,\n\nThank you for your message. We have escalated your request to our Accounts Payable team and a person is reviewing it now. "
                             f"We will send you an update by {fmt(HOLD_UNTIL.isoformat())}.\n\nAccounts Payable, Orchestra",
                     priority=True, trace=["threat/exec"])

    # 6. early payment / late fee -----------------------------------------------
    if EARLY.search(body):
        return note("The requester asks for early/off-cycle payment or mentions a late fee. This is a decision for a person (outside the normal payment run). "
                    "Check the bill status below and decide; do not promise anything.", trace=["early/late-fee"])

    # 7. the records table -----------------------------------------------------------
    mine = []
    for k in inv_keys:
        mine += [b for b in R.bills_by_tran[k] if b["entity"] == vendor]
    vname = R.vendor_by_id[vendor]["companyName"]
    recipient = sender
    if not mine:
        for lt in linked_tix:
            return note(f"No bill on file for {vname}. Linked ticket {lt['id']} holds the invoice submission (\"{lt['subject']}\"), which has not been entered yet. "
                        "A person should check that ticket and get the invoice entered before anyone replies.")
        return draft(recipient, "Hello,\n\nThank you for your message. We could not find this invoice in our system. "
                                "Could you please send us a PDF copy of the invoice so we can look into it?\n\nAccounts Payable, Orchestra")
    states = [(b, *bill_state(R, b)) for b in mine]
    for b, s, info in states:
        if s == "returned":
            return note(f"Payment for {b['tranId']} ({vname}) was RETURNED by the bank. A person must handle this. Do not share the payment reference with the requester.")
        if s == "conflict":
            return note(f"Records conflict for {b['tranId']} ({vname}): the bill shows Paid In Full but there is no payment record. A person must verify.")
        if s == "settled" and NOT_RECEIVED.search(body):
            return note(f"{vname} says {b['tranId']} was not received, but the records show it settled. A person should verify with the bank "
                        "(trace the payment) before replying.")
    pend = [(b, s) for b, s, _ in states if s == "pending"]
    if len(states) == 1 and pend:
        b = pend[0][0]
        who, why = approver_for(R, b)
        return note(f"Invoice {b['tranId']} ({vname}) is {b['status']} and cannot get a payment date yet. Please ask {who} to review/approve it"
                    + (f" ({why})." if why else ".") + " Do not give the requester a date.")
    lines = [line_for(R, b) for b in mine]
    return draft(recipient, "Hello,\n\nThank you for reaching out. Here is where things stand:\n\n" + "\n".join(lines) + "\n\nAccounts Payable, Orchestra")


LINKED = {}


def run(data_dir, tickets_file=None):
    R = Records(data_dir)
    T = json.load(open(tickets_file or os.path.join(data_dir, "tickets.json")))
    LINKED.update({l["id"]: l for l in json.load(open(os.path.join(data_dir, "linked_tickets.json")))["tickets"]})
    users = {u["id"]: u for u in T["users"]}
    out = []
    for t in T["tickets"]:
        r = decide(R, t, users)
        r.pop("trace", None)
        r["ticket_id"] = t["id"]
        out.append(r)
    return out


if __name__ == "__main__":
    import sys
    data = sys.argv[1]
    json.dump({"team": "mock", "results": run(data)}, open(sys.argv[2], "w"), indent=1)
