"""Document retrieval for the AP copilot (stdlib only).

The data pack has no PDF files, only attachment names. So this module builds a SYNTHETIC document
repository: invoice copies, remittance advices and a W-9 sample are generated on demand from the
financial records, so every number and date on a page is a record value. Nothing is invented:
fields the records do not hold (addresses, tax IDs, receipt dates) say so on the page.

What it does for a ticket:
  1. FIND   which documents are relevant (by the invoices and vendor the engine resolved)
  2. READ   fields come from the records, each page cites its source record
  3. GATE   decide per document whether it may be attached to the outgoing reply, and why not
Nothing is ever attached or sent by this module. A person approves attachments in the review step.
"""
import re

from engine import fmt, bill_state

W9_ASK = re.compile(r"\bw-?9\b|tax (form|id|identification)|\btin (number|no\b|#)|\b1099\b|taxpayer", re.I)
DOC_ASK = re.compile(r"\b(copy|copies|remittance|proof of payment|receipt|resend|re-send)\b|send (me |us )?(over )?(the |a |another )?(invoice|pdf|statement)", re.I)
MAX_DOCS = 8


# ------------------------------------------------------------------ tiny PDF writer
def _esc(s):
    return s.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)").encode("latin-1", "replace").decode("latin-1")


def make_pdf(title, rows, source, banner):
    """One Letter page. rows = [(label, value)] or ('', 'heading'). Returns PDF bytes."""
    c = []
    c.append("0.93 0.95 0.98 rg 0 742 612 50 re f")
    c.append("0.1 0.2 0.45 rg BT /F2 18 Tf 50 760 Td (" + _esc(title) + ") Tj ET")
    c.append("0.55 0.1 0.1 rg BT /F2 9 Tf 50 728 Td (" + _esc(banner) + ") Tj ET")
    y = 690
    for label, value in rows:
        if not label:
            y -= 8
            c.append("0.1 0.2 0.45 rg BT /F2 11 Tf 50 %d Td (%s) Tj ET" % (y, _esc(value)))
            y -= 18
            continue
        c.append("0.4 0.4 0.4 rg BT /F1 10 Tf 50 %d Td (%s) Tj ET" % (y, _esc(label)))
        c.append("0 0 0 rg BT /F2 11 Tf 210 %d Td (%s) Tj ET" % (y, _esc(str(value)[:70])))
        y -= 20
    c.append("0.5 0.5 0.5 rg BT /F1 8 Tf 50 40 Td (" + _esc("Source: " + source) + ") Tj ET")
    c.append("0.85 0.85 0.85 rg BT /F2 40 Tf 0.8 0.6 -0.6 0.8 120 250 Tm (SYNTHETIC SAMPLE) Tj ET")
    stream = "\n".join(c).encode("latin-1", "replace")
    objs = [b"<< /Type /Catalog /Pages 2 0 R >>", b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R /Resources << /Font << /F1 5 0 R /F2 6 0 R >> >> >>",
            b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream",
            b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>", b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold >>"]
    out, offs = b"%PDF-1.4\n", []
    for i, o in enumerate(objs, 1):
        offs.append(len(out))
        out += b"%d 0 obj\n" % i + o + b"\nendobj\n"
    x = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1)
    for o in offs:
        out += b"%010d 00000 n \n" % o
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF" % (len(objs) + 1, x)
    return out


BANNER = "SYNTHETIC DOCUMENT generated from the mock records for this prototype. Not a real document."


def _money(b):
    try:
        return f"{float(b['userTotal']):,.2f} {b['currency']}"
    except ValueError:
        return b["userTotal"]


# ------------------------------------------------------------------ the pages
def render(R, doc_id):
    """Return (filename, pdf bytes) or None. doc_id is 'invoice:<billId>', 'remit:<paymentId>' or 'w9:<vendorId>'."""
    kind, _, ident = doc_id.partition(":")
    if kind == "invoice":
        b = next((x for x in R.bills if x["internalId"] == ident), None)
        if not b:
            return None
        v = R.vendor_by_id.get(b["entity"], {})
        rows = [("", "Invoice details"), ("Vendor", b["entityName"]), ("Invoice number", b["tranId"]), ("Invoice date", fmt(b["tranDate"])),
                ("Due date", fmt(b["dueDate"])), ("Terms", v.get("terms") or "not in records"), ("Amount", _money(b)),
                ("PO number", b["poNumber"] or "none on record"), ("Description", b["memo"] or "none on record"),
                ("Billed to", b["subsidiary"]), ("", "Status in Orchestra's records"), ("Bill status", b["status"]), ("Approval", b["approvalStatus"])]
        return f"Invoice_{b['tranId']}.pdf", make_pdf("Invoice copy", rows, f"vendor bill {b['internalId']} ({b['tranId']})", BANNER)
    if kind == "remit":
        p = next((x for x in R.payments if x["internalId"] == ident), None)
        if not p:
            return None
        applied = [x["tranId"] for x in R.bills if x["internalId"] in re.split(r"[;,\s]+", p["appliedBills"])]
        rows = [("", "Payment details"), ("Vendor", p["entityName"]), ("Payment number", p["tranId"]), ("Payment date", fmt(p["tranDate"])),
                ("Method", p["paymentMethod"]), ("Reference", p["referenceNumber"]), ("Amount", f"{float(p['total']):,.2f}"),
                ("Applied to invoice(s)", ", ".join(applied) or "not in records"), ("Release status", p["custbody_release_status"]),
                ("Released on", fmt(p["custbody_released_date"]) if p["custbody_released_date"] else "not in records"),
                ("Settled on", fmt(p["custbody_settled_date"]) if p["custbody_settled_date"] else "not yet settled in records"),
                ("", "Banking details are never shown on remittance copies.")]
        return f"Remittance_{p['tranId']}.pdf", make_pdf("Remittance advice", rows, f"bill payment {p['internalId']} ({p['tranId']})", BANNER)
    if kind == "w9":
        v = R.vendor_by_id.get(ident)
        if not v:
            return None
        rows = [("", "Form W-9 (sample layout)"), ("Name", v["companyName"]), ("Entity type", "Individual / sole proprietor" if v["isPerson"] == "T" else "Business entity"),
                ("Tax ID (TIN)", "XX-XXX0000  [placeholder: the records hold no tax IDs]"), ("Address", "not in records"),
                ("Date received", "not in records"), ("Signed", "not in records"), ("Vendor record", f"{v['entityId']} ({'inactive' if v['isInactive'] == 'T' else 'active'})"),
                ("", "In a real system this is the scanned form and is restricted.")]
        return f"W9_{v['entityId']}.pdf", make_pdf("W-9 on file", rows, f"vendor record {v['internalId']}", "SYNTHETIC SAMPLE: contains no real tax ID. Generated from the mock records.")
    return None


# ------------------------------------------------------------------ find + gate
def find_documents(R, result, text):
    """Relevant documents for one ticket, each with an attach decision. Returns {'documents': [...], 'note': str|None}."""
    ev, otype = result["evidence"], result["output_type"]
    if not ev.get("vendor_id"):
        return {"documents": [], "note": "Not looked up: the tool stopped at an earlier check, so no vendor was resolved."}
    if not ev.get("authorized"):
        return {"documents": [], "note": "No documents retrieved: the sender could not be confirmed as allowed to ask about this vendor."}
    docs, vid = [], ev["vendor_id"]
    asked_doc, asked_w9 = bool(DOC_ASK.search(text)), bool(W9_ASK.search(text))

    # the single reason (if any) that blocks attaching anything to the reply
    if otype != "draft_reply":
        block = "Only a draft reply can carry attachments, and this ticket is not getting a draft."
    elif result.get("priority"):
        block = "A holding reply gives no payment details, so nothing is attached."
    elif result["flags"]:
        block = "This ticket is flagged, so nothing is attached."
    else:
        block = None

    def doc(did, kind, title, filename, why, sensitive=False, requested=False, extra_block=None):
        b = block or extra_block
        docs.append({"id": did, "type": kind, "title": title, "filename": filename, "why": why, "sensitive": sensitive,
                     "attach_allowed": b is None, "blocked_reason": b, "suggested": b is None and requested and not sensitive})

    for inv in ev.get("invoices", []):
        bill = next((x for x in R.bills_by_tran[inv["invoice"]] if x["entity"] == vid), None)
        if not bill:
            continue
        doc(f"invoice:{bill['internalId']}", "invoice", f"Invoice {inv['invoice']}", f"Invoice_{inv['invoice']}.pdf",
            "the invoice this ticket is about", requested=asked_doc)
        state, info = bill_state(R, bill)
        if state in ("settled", "released"):
            doc(f"remit:{info['internalId']}", "remittance", f"Remittance advice for {inv['invoice']}", f"Remittance_{info['tranId']}.pdf",
                "proof that this invoice was paid", requested=asked_doc)
    if asked_w9:
        v = R.vendor_by_id[vid]
        doc(f"w9:{vid}", "w9", f"W-9 on file for {v['companyName']}", f"W9_{v['entityId']}.pdf",
            "the sender asked about a W-9 or tax form", sensitive=True, requested=True)
    return {"documents": docs[:MAX_DOCS], "note": None if docs else "No supporting documents are relevant to this ticket."}


def check_attachments(found, ids, sensitive_ack):
    """Server-side gate. Returns (ok, error_message, accepted_docs)."""
    by_id = {d["id"]: d for d in found["documents"]}
    out = []
    for i in ids:
        d = by_id.get(i)
        if not d:
            return False, "One of the attachments is not a document found for this ticket.", []
        if not d["attach_allowed"]:
            return False, f"{d['title']} cannot be attached: {d['blocked_reason']}", []
        if d["sensitive"] and not sensitive_ack:
            return False, f"{d['title']} is a sensitive document. Tick the confirmation that the sender is entitled to it.", []
        out.append(d)
    return True, None, out
