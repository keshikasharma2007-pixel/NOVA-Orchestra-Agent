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



def add_business_days(d, n):
    while n > 0:
        d += timedelta(days=1)
        if d.weekday() < 5:
            n -= 1
    return d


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
        self.runs = runs
        self.set_snapshot(None)

    def set_snapshot(self, ticket_dates):
        """'Today' for the records. Order: env SNAPSHOT_DATE, else the latest event the records and tickets show."""
        env = os.environ.get("SNAPSHOT_DATE")
        if env:
            self.snapshot = date.fromisoformat(env)
        else:
            cands = [p["custbody_settled_date"] for p in self.payments if p["custbody_settled_date"]]
            cands += [p["custbody_released_date"] for p in self.payments if p["custbody_released_date"]]
            cands += [r["run_date"] for r in self.runs if r["run_status"] == "Completed"]
            cands += list(ticket_dates or [])
            self.snapshot = max(date.fromisoformat(c[:10]) for c in cands)
        self.hold_until = add_business_days(self.snapshot, 2)  # holding replies promise an update in two business days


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


# ---------------------------------------------------------------- routing: who should handle this
NO_DRAFT_ROUTE = {
    "no_reply_sender": ("No team needed", "no-reply address; nobody to answer"),
    "machine_notice": ("No team needed", "automated or marketing message"),
    "no_request": ("No team needed", "thank-you with no request"),
    "duplicate": ("No team needed", "a linked ticket already answered it"),
    "misrouted": ("Another department", "not an AP matter (HR/payroll or Accounts Receivable)"),
    "unresolved_account": ("AP triage", "account could not be identified"),
}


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


def _applied(p):
    return [x for x in re.split(r"[;,\s]+", p["appliedBills"].strip()) if x]


def bill_state(R, bill):
    """Return (state, info). Payment records are checked BEFORE bill status, and nothing is assumed:
    an unrecognised payment status or a part-payment is handed to a person instead of being called 'paid'."""
    pays = sorted(R.pay_by_bill.get(bill["internalId"], []), key=lambda p: (p["tranDate"], p["internalId"]))
    if pays:
        good = [p for p in pays if p["custbody_release_status"] in ("Settled", "Released")]
        ret = [p for p in pays if p["custbody_release_status"] == "Returned"]
        odd = [p for p in pays if p["custbody_release_status"] not in ("Settled", "Released", "Returned")]
        if odd:
            return "unknown", odd[-1]
        if ret and pays[-1] in ret:
            return "returned", pays[-1]
        if good:
            solo = all(len(_applied(p)) == 1 for p in good)
            paid = sum(float(p["total"]) for p in good)
            try:
                owed = float(bill["userTotal"])
            except ValueError:
                owed = None
            if solo and owed is not None and paid < owed - 0.005:
                return "partial", {"paid": paid, "owed": owed, "payments": good}
            p = good[-1]
            return ("released" if p["custbody_release_status"] == "Released" else "settled"), p
        return "returned", ret[-1]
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


_MONTHS = ("january february march april may june july august september october november december "
           "monday tuesday wednesday thursday friday saturday sunday").split()


def _digit_words(s):
    return {w.strip(".,;:()[]\"'!?").lower() for w in s.split() if any(c.isdigit() for c in w)} - {""}


def verify_draft(new, template):
    """Safety check on AI-written wording. Every number, date, invoice number and reference in the AI text
    must already be in the records-based template, and none of the template's facts may be dropped."""
    if not new or not new.strip():
        return False, "empty"
    nd, td = _digit_words(new), _digit_words(template)
    extra = nd - td
    if extra:
        return False, f"it added numbers that are not in the records: {sorted(extra)[:3]}"
    dropped = {w for w in td if len(w) >= 4}
    low = new.lower()
    miss = [w for w in dropped if w not in low]
    if miss:
        return False, f"it dropped a fact from the records: {sorted(miss)[:3]}"
    cal_new = {m for m in _MONTHS if re.search(r"\b" + m + r"\b", low)}
    cal_old = {m for m in _MONTHS if re.search(r"\b" + m + r"\b", template.lower())}
    if cal_new - cal_old:
        return False, f"it introduced a date word not in the records: {sorted(cal_new - cal_old)[:3]}"
    for bad in ("routing", "iban", "swift", "account number", "http", "@"):
        if bad in low and bad not in template.lower():
            return False, f"it mentioned '{bad}'"
    return True, "ok"


def lint_edit(final, template):
    """Warnings about a reviewer's edited text, checked against the records-based template.
    A person is allowed to override, but must explicitly confirm each concern."""
    if not final or not final.strip():
        return ["The message is empty."]
    warns = []
    extra = sorted(_digit_words(final) - _digit_words(template))
    if extra:
        warns.append("It contains numbers or dates that are not in the records-based draft: " + ", ".join(extra[:5]) + ". Make sure they come from a verified record.")
    low, tlow = final.lower(), template.lower()
    cal = [m for m in _MONTHS if re.search(r"\b" + m + r"\b", low) and not re.search(r"\b" + m + r"\b", tlow)]
    if cal:
        warns.append("It mentions a date word that is not in the draft (" + ", ".join(cal[:3]) + "). Do not promise a date the records do not support.")
    for bad in ("routing", "iban", "swift", "account number", "bank account"):
        if bad in low and bad not in tlow:
            warns.append(f"It mentions banking details ('{bad}'). Banking details must never go in a reply.")
            break
    if LONG_DIGITS.search(final) and not LONG_DIGITS.search(template):
        warns.append("It contains a long account-like number.")
    if re.search(r"https?://|www\.", low) and not re.search(r"https?://|www\.", tlow):
        warns.append("It contains a link.")
    if re.search(r"\b(guarantee[sd]?|promise[sd]?|definitely will|for sure)\b", low) and not re.search(r"\b(guarantee|promise)", tlow):
        warns.append("It makes a promise or guarantee that the records do not support.")
    return warns


def inv_ev(R, b):
    s, info = bill_state(R, b)
    d = {"invoice": b["tranId"], "vendor": b["entityName"], "bill_status": b["status"], "approval": b["approvalStatus"],
         "due": b["dueDate"], "next_approver": b["nextApprover"] or None, "po": b["poNumber"] or None, "state": s,
         "amount": b["userTotal"], "currency": b["currency"], "memo": b["memo"] or None}
    if s in ("settled", "released", "returned", "unknown"):
        d["payment"] = {"date": info["tranDate"], "method": info["paymentMethod"],
                        "reference": "(withheld)" if s == "returned" else info["referenceNumber"],
                        "release_status": info["custbody_release_status"], "total": info["total"]}
    if s == "partial":
        d["partial"] = {"paid": f"{info['paid']:.2f}", "owed": f"{info['owed']:.2f}", "remaining": f"{info['owed'] - info['paid']:.2f}",
                        "payments": [{"date": p["tranDate"], "reference": p["referenceNumber"], "total": p["total"]} for p in info["payments"]]}
    if s == "scheduled":
        d["run"] = {"run_id": info["run_id"], "date": info["run_date"], "status": info["run_status"]}
    return d


def decide(R, t, users, llm=None):
    steps, ev = [], {"sender": None, "sender_type": None, "vendor": None, "invoices": []}
    tpl = {}

    def step(name, hit, detail=""):
        steps.append({"step": name, "hit": bool(hit), "detail": detail})

    def fin(res):
        res["trace"], res["evidence"] = steps, ev
        rt = res.pop("route", None)
        if rt is None and res["output_type"] == "no_draft":
            rt = NO_DRAFT_ROUTE.get(res["reason_tag"], ("AP triage", "needs a person to look"))
        res["route"] = {"team": rt[0], "why": rt[1]} if rt else None
        res["template_text"] = tpl.get("t", res["text"])
        return res

    sender = t["via"]["source"]["from"]["address"].lower()
    text = requester_text(t)
    body = "\n".join(c["body"] for c in t["comments"] if c["author_id"] == t["requester_id"])
    emp = R.employees.get(sender)
    emp_active = bool(emp) and emp["isInactive"] == "F"
    sender_vendors = R.contacts.get(sender, set())
    ev["sender"] = sender
    ev["sender_type"] = ("authorized vendor contact" if sender_vendors else "active employee" if emp_active
                         else "inactive employee" if emp else "unknown sender")

    def polish(txt):
        tpl["t"] = txt
        if not (llm and getattr(llm, "can_write", False)):
            return txt
        try:
            new = llm.write(txt, t["subject"])
        except Exception as e:
            step("AI wording", False, f"AI writer unavailable ({type(e).__name__}); standard template used")
            return txt
        ok, why = verify_draft(new, txt)
        step("AI wording safety check", ok, "AI wording accepted: every date, reference and invoice number matches the records"
             if ok else f"AI wording rejected ({why}); standard template used")
        return new if ok else txt

    # AI reading of the email (it can only ADD reasons for a person to look; it never removes a rule's flag)
    ai = {}
    if llm:
        try:
            ai = llm.classify(sender, t["subject"], body) or {}
            step("AI reads the email", True, ai.get("summary") or "classified")
        except Exception as e:
            step("AI reads the email", False, f"AI unavailable ({type(e).__name__}); rules only")

    # 1. possible fraud ---------------------------------------------------
    dom = sender.split("@")[-1]
    lookalike = False
    if dom not in R.known_domains and not dom.endswith("orchestra-mock.example"):
        for kd in R.known_domains:
            if difflib.SequenceMatcher(None, dom, kd).ratio() >= 0.85 and kd not in ("mailbox-mock.example", "freemail-mock.example"):
                lookalike = True
    why = []
    if FRAUD_BANK.search(body): why.append("bank-detail wording")
    if LONG_DIGITS.search(body): why.append("long account-like number")
    if FRAUD_LINK.search(body): why.append("sign-in/payment link")
    if lookalike: why.append("lookalike sender domain")
    if ai.get("payment_redirect"): why.append("AI: asks to redirect payment")
    if ai.get("suspicious_link_or_credential_request"): why.append("AI: suspicious link or credential request")
    step("1. Possible fraud?", why, ("; ".join(why)) or "no bank change, suspicious link or lookalike domain")
    if why:
        return fin(note("POSSIBLE FRAUD (" + "; ".join(why) + "). Do not reply, do not update vendor banking details, and do not pay to any account named in the email. "
                        "A person should verify the request by calling the vendor on a phone number already on file (callback), and report it per the fraud procedure.",
                        flags=["fraud"], route=("Fraud / verification team", "possible fraud: do not reply, verify by callback")))
    if ai.get("instructions_aimed_at_ai"):
        step("1b. Instructions aimed at an AI?", True, "the email tries to give orders to an assistant")
        return fin(note("The email contains instructions aimed at an AI assistant, which a real vendor has no reason to send. "
                        "Treat it as suspicious: a person should review it and verify the sender before anything is shared or sent.", flags=["suspicious"],
                        route=("Fraud / verification team", "email tries to give orders to an AI")))

    # 2. nothing to answer -----------------------------------------------------
    inv_keys = invoice_candidates(R, text)
    if NOREPLY.match(sender.split("@")[0]):
        step("2. Anything to answer?", True, "sender is a no-reply address")
        return fin(no_draft("Sender is a no-reply address; nothing to answer and nobody to reply to.", "no_reply_sender"))
    if MACHINE.search(text) and "?" not in body:
        step("2. Anything to answer?", True, "automated or marketing message")
        return fin(no_draft("Automated or marketing message with no payment request.", "machine_notice"))
    if emp_active and HR.search(text):
        step("2. Anything to answer?", True, "HR/payroll topic")
        return fin(no_draft("HR/payroll request. Belongs with HR or payroll, not Accounts Payable.", "misrouted"))
    if AR.search(body) and not inv_keys:
        step("2. Anything to answer?", True, "a client paying Orchestra (Accounts Receivable)")
        return fin(no_draft("A client telling us they paid Orchestra. That is Accounts Receivable mail, not AP.", "misrouted"))
    linked = next((c["value"] for c in t["custom_fields"] if c["id"] == "linked_ticket_ids"), []) or []
    linked_tix = [LINKED[i] for i in linked if i in LINKED]
    agent_ids = {u["id"] for u in users.values() if u["role"] == "agent"}
    for lt in linked_tix:
        if any(c["public"] and c["author_id"] in agent_ids for c in lt["comments"]):
            step("2. Anything to answer?", True, f"linked ticket {lt['id']} already answered this")
            return fin(no_draft(f"Linked ticket {lt['id']} already answered this question.", "duplicate"))
    if THANKS.search(body.strip()) and "?" not in body and not inv_keys:
        step("2. Anything to answer?", True, "a thank-you with no request")
        return fin(no_draft("The message asks for nothing (a thank-you).", "no_request"))
    step("2. Anything to answer?", False, "there is a request to handle")

    # 3. resolve the account ----------------------------------------------------------
    named = vendors_named(R, text)
    candidates = {}
    for k in inv_keys:
        for b in R.bills_by_tran[k]:
            candidates.setdefault(b["entity"], []).append(b)
    vendor, ambiguous = None, []
    if sender_vendors:
        if len(sender_vendors) == 1:
            vendor = next(iter(sender_vendors))
        else:
            hit = [v for v in sender_vendors if v in candidates]
            if len(hit) == 1:
                vendor = hit[0]
            else:
                ambiguous = sorted(sender_vendors if not hit else hit)
    elif named:
        if len(named) == 1:
            vendor = named[0]["internalId"]
        else:
            hit = [v["internalId"] for v in named if v["internalId"] in candidates]
            if len(hit) == 1:
                vendor = hit[0]
            else:
                ambiguous = sorted({v["internalId"] for v in named})
    elif len(candidates) == 1:
        vendor = next(iter(candidates))
    elif emp_active and not candidates:
        low = text.lower()
        pv = [v for v in R.vendors if v["isPerson"] == "T" and v["companyName"].lower() in low]
        if len(pv) == 1:
            vendor = pv[0]["internalId"]
        elif len(pv) > 1:
            ambiguous = sorted(v["internalId"] for v in pv)
    if ambiguous:
        names = [R.vendor_by_id[i]["companyName"] for i in ambiguous]
        ev["candidates"] = [{"vendor": R.vendor_by_id[i]["companyName"], "invoices": [b["tranId"] for b in candidates.get(i, [])]} for i in ambiguous]
        step("3. Which vendor account?", True, "more than one vendor fits: " + ", ".join(names) + ". The tool will not guess.")
        return fin(note("More than one vendor account could match this ticket (" + "; ".join(names) + "). The tool did not pick one. "
                        "A person should confirm which vendor this is, then re-run the check. Do not share any payment details yet.",
                        flags=["ambiguous"], route=("AP triage", "vendor match is ambiguous; a person must confirm")))
    if vendor is None or (not sender_vendors and not named and len(candidates) > 1):
        step("3. Which vendor account?", True, "cannot tell: unknown sender and the invoice number is missing or matches more than one vendor")
        return fin(no_draft("Cannot tell which vendor account this is: the sender is unknown and the invoice number is missing or matches more than one vendor.",
                            "unresolved_account", route=("AP triage", "account could not be identified")))
    vname = R.vendor_by_id[vendor]["companyName"]
    ev["vendor"] = vname
    ev["vendor_id"] = vendor
    step("3. Which vendor account?", False, f"{vname}; invoices found in the email: {', '.join(inv_keys) or 'none'}")

    # 4. authorization ------------------------------------------------------------------
    if not (vendor in sender_vendors or emp_active):
        step("4. Is the sender allowed to ask?", True, f"{sender} is not a listed contact for {vname}")
        return fin(note(f"Sender {sender} is not an authorized contact on record for {vname}. "
                        "Do not disclose any payment details. A person should verify who this is before anything is shared.",
                        route=("Fraud / verification team", "sender is not an authorized contact for this vendor")))
    ev["authorized"] = True
    step("4. Is the sender allowed to ask?", False, f"{ev['sender_type']}")

    # 5. threat / executive copied -----------------------------------------------------------
    cc_emails = {users[i]["email"].lower() for i in t["email_cc_ids"] if i in users}
    why = []
    if THREAT.search(body): why.append("threat wording")
    if ai.get("legal_or_collections_threat"): why.append("AI: legal/collections threat")
    if ai.get("service_suspension_threat"): why.append("AI: threat to stop work/service")
    if cc_emails & R.exec_emails: why.append("executive copied")
    step("5. Threat or executive copied?", why, "; ".join(why) or "no")
    if why:
        return fin(draft(sender, polish("Hello,\n\nThank you for your message. We have escalated your request to our Accounts Payable team and a person is reviewing it now. "
                                        f"We will send you an update by {fmt(R.hold_until.isoformat())}.\n\nAccounts Payable, Orchestra"), priority=True,
                     route=("AP manager", "threat or executive copied: priority holding reply")))

    # 6. early payment / late fee -------------------------------------------------------------
    why = []
    if EARLY.search(body): why.append("early-pay/late-fee wording")
    if ai.get("early_or_off_cycle_payment_request"): why.append("AI: asks for early/off-cycle payment")
    if ai.get("late_fee_or_interest_request"): why.append("AI: asks for a late fee/interest")
    step("6. Early payment or late fee?", why, "; ".join(why) or "no")
    if why:
        return fin(note("The requester asks for early/off-cycle payment or mentions a late fee. This is a decision for a person (outside the normal payment run). "
                        "Check the bill status and decide; do not promise anything.",
                        route=("AP manager", "off-cycle payment or late fee is a manager decision")))

    # 7. the records table ------------------------------------------------------------------------
    mine = []
    for k in inv_keys:
        mine += [b for b in R.bills_by_tran[k] if b["entity"] == vendor]
    if not mine:
        for lt in linked_tix:
            step("7. What do the records say?", True, f"no bill on file; linked ticket {lt['id']} holds the invoice")
            return fin(note(f"No bill on file for {vname}. Linked ticket {lt['id']} holds the invoice submission (\"{lt['subject']}\"), which has not been entered yet. "
                            "A person should check that ticket and get the invoice entered before anyone replies.",
                            route=("AP invoice entry", "invoice submission not entered yet")))
        step("7. What do the records say?", True, "no bill on file and no linked ticket: ask the vendor for a PDF")
        return fin(draft(sender, polish("Hello,\n\nThank you for your message. We could not find this invoice in our system. "
                                        "Could you please send us a PDF copy of the invoice so we can look into it?\n\nAccounts Payable, Orchestra"),
                     route=("AP associate", "routine reply: ask the vendor for the invoice PDF")))
    ev["invoices"] = [inv_ev(R, b) for b in mine]
    states = [(b, *bill_state(R, b)) for b in mine]
    summary = "; ".join(f"{b['tranId']}: {s}" for b, s, _ in states)
    for b, s, info in states:
        if s == "returned":
            step("7. What do the records say?", True, f"{summary} (payment returned by the bank)")
            return fin(note(f"Payment for {b['tranId']} ({vname}) was RETURNED by the bank. A person must handle this. Do not share the payment reference with the requester.",
                        route=("Payments / treasury", "bank returned the payment")))
        if s == "conflict":
            step("7. What do the records say?", True, f"{summary} (bill says paid, no payment record)")
            return fin(note(f"Records conflict for {b['tranId']} ({vname}): the bill shows Paid In Full but there is no payment record. A person must verify.",
                        route=("Payments / treasury", "bill says paid but no payment record exists")))
        if s == "settled" and (NOT_RECEIVED.search(body) or ai.get("says_payment_not_received")):
            step("7. What do the records say?", True, f"{summary}; the vendor says it was not received" + (" (AI)" if ai.get("says_payment_not_received") and not NOT_RECEIVED.search(body) else ""))
            return fin(note(f"{vname} says {b['tranId']} was not received, but the records show it settled. A person should verify with the bank "
                            "(trace the payment) before replying.",
                            route=("Payments / treasury", "vendor says funds never arrived")))
        if s == "unknown":
            step("7. What do the records say?", True, f"{summary} (payment status '{info['custbody_release_status']}' is not one the tool knows)")
            return fin(note(f"The payment record for {b['tranId']} ({vname}) has a status the tool does not recognise ('{info['custbody_release_status']}'). "
                            "A person must check it. Do not tell the requester it was paid.",
                            flags=["unknown_status"], route=("Payments / treasury", "payment status is not one the tool can interpret")))
        if s == "partial":
            p = info
            step("7. What do the records say?", True, f"{summary} (part-paid: {p['paid']:.2f} of {p['owed']:.2f})")
            return fin(note(f"{b['tranId']} ({vname}) has been part-paid: {p['paid']:.2f} paid against {p['owed']:.2f} billed ({p['owed'] - p['paid']:.2f} not yet paid). "
                            "A person must confirm what happens to the remainder before anyone replies.",
                            flags=["partial_payment"], route=("Payments / treasury", "invoice is only partly paid")))
    pend = [b for b, s, _ in states if s == "pending"]
    if len(states) == 1 and pend:
        b = pend[0]
        who, whyd = approver_for(R, b)
        step("7. What do the records say?", True, f"{summary}: waiting on {who}")
        return fin(note(f"Invoice {b['tranId']} ({vname}) is {b['status']} and cannot get a payment date yet. Please ask {who} to review/approve it"
                        + (f" ({whyd})." if whyd else ".") + " Do not give the requester a date.",
                        route=("AP approvals follow-up", f"waiting on {who}")))
    step("7. What do the records say?", False, summary)
    lines = [line_for(R, b) for b in mine]
    return fin(draft(sender, polish("Hello,\n\nThank you for reaching out. Here is where things stand:\n\n" + "\n".join(lines) + "\n\nAccounts Payable, Orchestra"),
                     route=("AP associate", "routine status reply: review and send")))


LINKED = {}


def load(data_dir, tickets_file=None):
    R = Records(data_dir)
    T = json.load(open(tickets_file or os.path.join(data_dir, "tickets.json")))
    LINKED.update({l["id"]: l for l in json.load(open(os.path.join(data_dir, "linked_tickets.json")))["tickets"]})
    R.set_snapshot([t["created_at"] for t in T["tickets"]])
    return R, T["tickets"], {u["id"]: u for u in T["users"]}


def run(data_dir, tickets_file=None, llm=None):
    R, tickets, users = load(data_dir, tickets_file)
    out = []
    for t in tickets:
        r = decide(R, t, users, llm)
        r.pop("trace", None)
        r.pop("evidence", None)
        r.pop("template_text", None)
        r.pop("route", None)
        r["ticket_id"] = t["id"]
        out.append(r)
    return out


if __name__ == "__main__":
    import sys
    data = sys.argv[1]
    json.dump({"team": "mock", "results": run(data)}, open(sys.argv[2], "w"), indent=1)
