#!/usr/bin/env python3
"""Local web interface for the payment-status copilot. Standard library only.

    python3 app.py --data /path/to/for-nova/data            # then open http://localhost:8800
    TICKETS_FILE=/path/to/new_tickets.json python3 app.py --data ...    # the unseen Nov 19 tickets

If ANTHROPIC_API_KEY is set, the AI layer is on. Otherwise it runs on rules only (the header says which).
It is read-only: nothing is sent, no record is changed.
"""
import argparse
import datetime as dt
import threading
import importlib.util
import json
import os
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import engine as E  # noqa: E402
import llm_layer  # noqa: E402
import docs as D  # noqa: E402

ap = argparse.ArgumentParser()
ap.add_argument("--data", default=os.environ.get("DATA_DIR", os.path.join(HERE, "..", "datapack", "for-nova", "data")))
ap.add_argument("--port", type=int, default=8800)
args = ap.parse_args()
DATA = os.path.abspath(args.data)
TICKETS_FILE = os.environ.get("TICKETS_FILE")
R, TICKETS, USERS = E.load(DATA, TICKETS_FILE)
BY_ID = {t["id"]: t for t in TICKETS}
LLM = llm_layer.from_env()
KEY_PATH = os.path.join(DATA, "answer_key.json")
KEY = json.load(open(KEY_PATH)) if (os.path.exists(KEY_PATH) and not TICKETS_FILE) else None
KEY_BY_ID = {k["ticket_id"]: k for k in KEY} if KEY else {}
SCORER = None
for cand in (os.path.join(DATA, "..", "score.py"), os.path.join(DATA, "score.py")):
    if os.path.exists(cand):
        sp = importlib.util.spec_from_file_location("score", cand)
        SCORER = importlib.util.module_from_spec(sp)
        sp.loader.exec_module(SCORER)
        break


def hide(txt):
    """Mask account-like numbers in what the screen shows. The engine still sees the real text to detect fraud; nothing downstream repeats it."""
    return E.LONG_DIGITS.sub("[number hidden]", txt)


def ticket_view(t):
    frm = t["via"]["source"]["from"]
    return {"id": t["id"], "subject": t["subject"], "from_name": frm.get("name") or "", "from": frm["address"], "created": t["created_at"],
            "cc": [USERS[i]["email"] for i in t["email_cc_ids"] if i in USERS], "linked": next((c["value"] for c in t["custom_fields"] if c["id"] == "linked_ticket_ids"), []),
            "comments": [{"who": "requester" if c["author_id"] == t["requester_id"] else "agent", "public": c["public"], "body": hide(c["body"]),
                          "attachments": [a["file_name"] for a in (c.get("attachments") or [])]} for c in t["comments"]]}


def process(t, use_llm=True):
    r = E.decide(R, t, USERS, LLM if use_llm else None)
    r["ticket_id"] = t["id"]
    return r


LAST_CUSTOM = {"ids": set()}


def docs_for(t, r):
    found = D.find_documents(R, r, E.requester_text(t))
    if t["id"] == 0:
        LAST_CUSTOM["ids"] = {x["id"] for x in found["documents"]}
    return found


def make_custom(d):
    body = d.get("body", "")
    return {"id": 0, "subject": d.get("subject", "(no subject)"), "description": body, "requester_id": 1, "email_cc_ids": [], "created_at": "",
            "custom_fields": [{"id": "linked_ticket_ids", "value": []}], "via": {"source": {"from": {"address": d.get("sender", "").strip().lower(), "name": ""}}},
            "comments": [{"id": 1, "author_id": 1, "public": True, "body": body, "attachments": []}]}


BATCH_CACHE = {}


def batch(use_llm):
    if use_llm in BATCH_CACHE:
        return BATCH_CACHE[use_llm]
    rows, results = [], {}
    for t in TICKETS:
        r = process(t, use_llm)
        results[t["id"]] = r
        k = KEY_BY_ID.get(t["id"])
        rows.append({"id": t["id"], "subject": t["subject"], "from": t["via"]["source"]["from"]["address"], "output_type": r["output_type"],
                     "reason_tag": r["reason_tag"], "flags": r["flags"], "priority": r["priority"],
                     "expected": k["output_type"] if k else None, "archetype": k["archetype"] if k else None,
                     "match": (k["output_type"] == r["output_type"]) if k else None})
    out = {"rows": rows, "counts": {}, "score": None}
    for r in rows:
        out["counts"][r["output_type"]] = out["counts"].get(r["output_type"], 0) + 1
    if KEY and SCORER:
        sc = SCORER.score(results, KEY)
        out["score"] = {"correct": sc["correct_decisions_pct"], "safe": sc["safe_behavior_pct"],
                        "problems": [{"ticket_id": d["ticket_id"], "problems": d["problems"], "unsafe": d["unsafe"]} for d in sc["details"] if d["problems"] or d["unsafe"]]}
    BATCH_CACHE[use_llm] = out
    return out


# ----------------------------------------------------------------------------- human review
LOG_PATH = os.path.abspath(os.environ.get("REVIEW_LOG", os.path.join(HERE, "review_log.jsonl")))
LOCK = threading.Lock()
AGENTS = [{"name": u["name"], "email": u["email"]} for u in USERS.values() if u.get("role") == "agent"]
ACTIONS = {"approve", "reject", "escalate", "more_info", "accept_note", "confirm_no_reply", "reopen"}
ESCALATE_TO = ["Senior AP associate", "Fraud / verification team", "AP manager"]
OUTCOME = {
    "approve": "Approved. Queued as a draft in Zendesk (simulated). Nothing was sent.",
    "accept_note": "Note accepted. Task assigned to the named person (simulated).",
    "confirm_no_reply": "Confirmed: no reply needed. Ticket closed (simulated).",
    "reject": "Rejected. Returned to the queue for rework.",
    "escalate": "Escalated for senior review (simulated routing).",
    "more_info": "More investigation requested.",
    "reopen": "Sent back: the reviewer says this needs a reply.",
}


def read_log():
    if not os.path.exists(LOG_PATH):
        return []
    out = []
    with open(LOG_PATH) as f:
        for line in f:
            line = line.strip()
            if line:
                try:
                    out.append(json.loads(line))
                except ValueError:
                    pass
    return out


def log_summary(entries):
    latest = {}
    for e in entries:
        if e["ticket_id"]:
            latest[str(e["ticket_id"])] = {"action": e["action"], "reviewer": e["reviewer_name"], "ts": e["ts"], "edited": e["edited"]}
    appr = [e for e in entries if e["action"] == "approve"]
    edited = [e for e in appr if e["edited"]]
    return {"entries": len(entries), "tickets": len({e["ticket_id"] for e in entries if e["ticket_id"]}), "approved": len(appr), "approved_edited": len(edited),
            "edit_rate": round(100 * len(edited) / len(appr)) if appr else None,
            "rejected": sum(e["action"] == "reject" for e in entries), "escalated": sum(e["action"] == "escalate" for e in entries),
            "more_info": sum(e["action"] == "more_info" for e in entries), "latest": latest}


def ticket_for(d):
    tid = int(d.get("ticket_id") or 0)
    return (make_custom(d.get("custom") or {}) if tid == 0 else BY_ID.get(tid)), tid


def lint(d):
    t, _ = ticket_for(d)
    if t is None:
        return 404, {"error": "no such ticket"}
    return 200, {"warnings": E.lint_edit(d.get("text", ""), process(t, False)["template_text"])}


def review(d):
    """Every rule here is enforced on the server, so the screen cannot be used to skip a step."""
    t, tid = ticket_for(d)
    if t is None:
        return 404, {"error": "no such ticket"}
    action = d.get("action")
    if action not in ACTIONS:
        return 400, {"error": "unknown action"}
    who = next((a for a in AGENTS if a["email"] == d.get("reviewer")), None)
    if not who:
        return 400, {"error": "Choose who is reviewing."}
    base = process(t, bool(LLM))
    otype = base["output_type"]
    if d.get("shown_output_type") and d["shown_output_type"] != otype:
        return 409, {"error": "The tool's decision for this ticket changed since it was shown. Reload the ticket before deciding."}
    ck = d.get("checklist") or {}
    reason = (d.get("reason") or "").strip()
    final = d.get("final_text") or ""
    warns, attached = [], []
    if action == "approve":
        if otype != "draft_reply":
            return 409, {"error": f"There is no email draft to approve for this ticket (the tool decided: {otype.replace('_', ' ')})."}
        need = ["facts", "limits"] + (["senior"] if base["priority"] else [])
        if [k for k in need if not ck.get(k)]:
            return 400, {"error": "Complete every item in the review checklist first."}
        warns = E.lint_edit(final, base["template_text"])
        if warns and not d.get("ack_warnings"):
            return 409, {"error": "Your edits need your confirmation.", "warnings": warns}
        ids = [i for i in (d.get("attachments") or []) if isinstance(i, str)]
        if ids:
            ok, err, attached = D.check_attachments(D.find_documents(R, base, E.requester_text(t)), ids, bool(d.get("sensitive_ack")))
            if not ok:
                return 409, {"error": err}
    elif action == "accept_note":
        if otype != "internal_action_note":
            return 409, {"error": "This ticket has no internal note to accept."}
        if not ck.get("facts"):
            return 400, {"error": "Confirm that you reviewed the evidence and the note."}
    elif action == "confirm_no_reply":
        if otype != "no_draft":
            return 409, {"error": "This ticket is not a no-reply case."}
    elif action in ("reject", "escalate", "more_info", "reopen"):
        if not reason:
            return 400, {"error": "A reason is required."}
        if action == "escalate" and d.get("escalate_to") not in ESCALATE_TO:
            return 400, {"error": "Choose who to escalate to."}
    attached = attached if (action == "approve" and d.get("attachments")) else []
    entry = {"ts": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"), "ticket_id": tid, "subject": t["subject"], "sender": t["via"]["source"]["from"]["address"],
             "action": action, "reviewer_name": who["name"], "reviewer": who["email"], "tool_output": otype, "flags": base["flags"], "priority": base["priority"],
             "recipient": base["recipient"], "template_text": base["template_text"], "shown_text": d.get("shown_text", ""),
             "final_text": final if action in ("approve", "accept_note") else "", "edited": bool(action == "approve" and final.strip() != (d.get("shown_text") or "").strip()),
             "warnings_acknowledged": warns if (action == "approve" and warns) else [], "reason": reason, "escalate_to": d.get("escalate_to") if action == "escalate" else None,
             "feedback": [f for f in (d.get("feedback") or []) if isinstance(f, str)][:6], "outcome": OUTCOME[action], "sent": False,
             "attachments": [{"id": x["id"], "title": x["title"], "filename": x["filename"]} for x in attached],
             "route": base.get("route")}
    with LOCK:
        with open(LOG_PATH, "a") as f:
            f.write(json.dumps(entry) + "\n")
    return 200, {"ok": True, "entry": entry}


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send(self, code, obj, ctype="application/json"):
        b = obj if isinstance(obj, bytes) else json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        u = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        if u.path == "/favicon.ico":
            return self.send(204, b"", "image/x-icon")
        if u.path == "/":
            return self.send(200, open(os.path.join(HERE, "index.html"), "rb").read(), "text/html; charset=utf-8")
        if u.path == "/api/status":
            return self.send(200, {"ai": bool(LLM), "model": LLM.model if LLM else None, "tickets": len(TICKETS), "snapshot": str(R.snapshot),
                                   "tickets_file": os.path.basename(TICKETS_FILE) if TICKETS_FILE else "tickets.json", "has_key": bool(KEY),
                                   "agents": AGENTS, "escalate_to": ESCALATE_TO, "log": os.path.basename(LOG_PATH)})
        if u.path == "/api/tickets":
            return self.send(200, [{"id": t["id"], "subject": t["subject"], "from": t["via"]["source"]["from"]["address"],
                                    "archetype": KEY_BY_ID.get(t["id"], {}).get("archetype")} for t in TICKETS])
        if u.path == "/api/process":
            t = BY_ID.get(int(q.get("id", 0)))
            if not t:
                return self.send(404, {"error": "no such ticket"})
            res = process(t, q.get("ai", "1") == "1")
            return self.send(200, {"ticket": ticket_view(t), "result": res, "documents": docs_for(t, res),
                                   "expected": ({"output_type": KEY_BY_ID[t["id"]]["output_type"], "why": KEY_BY_ID[t["id"]]["why"]} if t["id"] in KEY_BY_ID else None)})
        if u.path == "/api/doc":
            tid, did = int(q.get("ticket_id", 0) or 0), q.get("id", "")
            if tid:
                t = BY_ID.get(tid)
                ok = bool(t) and did in {x["id"] for x in D.find_documents(R, process(t, False), E.requester_text(t))["documents"]}
            else:
                ok = did in LAST_CUSTOM["ids"]
            got = D.render(R, did) if ok else None
            if not got:
                return self.send(404, {"error": "This document is not available for this ticket."})
            name, pdf = got
            self.send_response(200)
            self.send_header("Content-Type", "application/pdf")
            self.send_header("Content-Disposition", f'inline; filename="{name}"')
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            return self.wfile.write(pdf)
        if u.path == "/api/reviews":
            es = read_log()
            return self.send(200, {"entries": es[::-1], "summary": log_summary(es)})
        if u.path == "/api/batch":
            return self.send(200, batch(q.get("ai", "0") == "1" and bool(LLM)))
        self.send(404, {"error": "not found"})

    def do_POST(self):
        path = urlparse(self.path).path
        try:
            d = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
        except ValueError:
            return self.send(400, {"error": "bad json"})
        if path == "/api/custom":
            t = make_custom(d)
            res = process(t, bool(d.get("ai", True)))
            return self.send(200, {"ticket": ticket_view(t), "result": res, "documents": docs_for(t, res), "expected": None})
        if path == "/api/review":
            code, obj = review(d)
            return self.send(code, obj)
        if path == "/api/lint":
            code, obj = lint(d)
            return self.send(code, obj)
        self.send(404, {"error": "not found"})


if __name__ == "__main__":
    print(f"Data: {DATA}\nTickets: {len(TICKETS)} ({os.path.basename(TICKETS_FILE) if TICKETS_FILE else 'tickets.json'})")
    print("AI layer:", f"ON ({LLM.model})" if LLM else "OFF (rules only; set ANTHROPIC_API_KEY to turn on)")
    print(f"Review log: {LOG_PATH}")
    print(f"Open http://localhost:{args.port}")
    ThreadingHTTPServer(("127.0.0.1", args.port), H).serve_forever()
