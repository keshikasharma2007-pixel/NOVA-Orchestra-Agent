"""End-to-end tests of the human-review rules, over real HTTP against a throwaway server and log file."""
import json, os, subprocess, sys, tempfile, time, urllib.request, urllib.error
HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.environ.get('DATA_DIR', '/home/claude/datapack/for-nova/data')
PORT = 8811
log = os.path.join(tempfile.mkdtemp(), 'log.jsonl')
env = dict(os.environ, REVIEW_LOG=log); env.pop('ANTHROPIC_API_KEY', None)
srv = subprocess.Popen([sys.executable, os.path.join(HERE, 'app.py'), '--data', DATA, '--port', str(PORT)], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
ok = fail = 0
def call(path, body=None):
    req = urllib.request.Request(f'http://127.0.0.1:{PORT}{path}', data=json.dumps(body).encode() if body is not None else None, method='POST' if body is not None else 'GET')
    try:
        with urllib.request.urlopen(req) as r: return r.status, json.load(r)
    except urllib.error.HTTPError as e: return e.code, json.load(e)
def check(name, cond):
    global ok, fail
    ok += bool(cond); fail += (not cond); print(('PASS ' if cond else 'FAIL ') + name)
try:
    for _ in range(40):
        try: st = call('/api/status')[1]; break
        except Exception: time.sleep(.25)
    who = st['agents'][0]['email']
    CK = {'facts': True, 'limits': True}
    def rv(tid, action, **kw):
        shown = call(f'/api/process?id={tid}&ai=0')[1]['result']
        b = dict(ticket_id=tid, action=action, reviewer=who, shown_output_type=shown['output_type'], shown_text=shown['text'], final_text=shown['text'], checklist=CK); b.update(kw)
        return call('/api/review', b)
    check("status lists reviewers and escalation targets", len(st['agents']) >= 1 and len(st['escalate_to']) == 3)
    c, _ = rv(41249, 'approve', reviewer=''); check("approve without choosing a reviewer is refused (400)", c == 400)
    c, _ = rv(41249, 'approve', checklist={}); check("approve without the checklist is refused (400)", c == 400)
    c, r = rv(41249, 'approve'); check("approve a clean draft -> 200, not sent, not edited", c == 200 and r['entry']['sent'] is False and r['entry']['edited'] is False)
    shown = call('/api/process?id=41249&ai=0')[1]['result']['text']
    c, r = rv(41249, 'approve', final_text=shown + "\nIt will arrive by Friday, November 20, 2026.")
    check("an edit that adds a date -> 409 with warnings", c == 409 and r.get('warnings'))
    c, r = rv(41249, 'approve', final_text=shown + "\nIt will arrive by Friday, November 20, 2026.", ack_warnings=True)
    check("same edit with explicit confirmation -> 200, logged as edited with the warnings", c == 200 and r['entry']['edited'] and r['entry']['warnings_acknowledged'])
    c, r = rv(41249, 'approve', final_text=shown + "\nRouting number 123456789.")
    check("edit adding bank details is warned about", c == 409 and any('bank' in w.lower() for w in r['warnings']))
    c, r = rv(41249, 'approve', final_text="   "); check("empty message cannot be approved without confirming the warning", c == 409)
    c, r = rv(41476, 'approve'); check("cannot 'approve' a fraud ticket (it has no email draft) -> 409", c == 409)
    c, r = rv(41252, 'approve'); check("cannot 'approve' a no-draft ticket -> 409", c == 409)
    c, r = rv(41476, 'accept_note', checklist={}); check("accept note without confirming review -> 400", c == 400)
    c, r = rv(41476, 'accept_note'); check("accept the fraud note -> 200", c == 200 and r['entry']['flags'] == ['fraud'])
    c, r = rv(41249, 'reject', reason=''); check("reject without a reason -> 400", c == 400)
    c, r = rv(41249, 'reject', reason='Wrong facts'); check("reject with a reason -> 200", c == 200)
    c, r = rv(41249, 'escalate', reason='check', escalate_to='Nobody'); check("escalate to an unknown target -> 400", c == 400)
    c, r = rv(41249, 'escalate', reason='check', escalate_to='Senior AP associate'); check("escalate with target and reason -> 200", c == 200)
    c, r = rv(41249, 'more_info', reason=''); check("request more investigation needs a note -> 400", c == 400)
    c, r = rv(41252, 'confirm_no_reply'); check("confirm no-reply on a no-draft ticket -> 200", c == 200)
    c, r = rv(41249, 'confirm_no_reply'); check("confirm no-reply on a ticket that has a draft -> 409", c == 409)
    c, r = rv(41249, 'approve', shown_output_type='no_draft'); check("stale decision on screen is refused -> 409", c == 409)
    c, r = rv(41448, 'approve'); check("priority holding reply needs the senior-reviewer checkbox -> 400", c == 400)
    c, r = rv(41448, 'approve', checklist={'facts': True, 'limits': True, 'senior': True}); check("priority holding reply with it -> 200", c == 200 and r['entry']['priority'])
    c, r = call('/api/lint', {'ticket_id': 41249, 'text': shown}); check("lint: unchanged draft has no warnings", c == 200 and r['warnings'] == [])
    c, r = call('/api/lint', {'ticket_id': 41249, 'text': shown + " Account number 000851180"}); check("lint: account number is flagged", c == 200 and r['warnings'])
    c, r = call('/api/reviews'); s = r['summary']; es = r['entries']
    check("summary counts approvals, edits, rejects, escalations", s['approved'] == 3 and s['approved_edited'] == 1 and s['rejected'] == 1 and s['escalated'] == 1 and s['edit_rate'] == 33)
    check("every logged entry says sent: false", all(e['sent'] is False for e in es))
    check("log file is on disk, one JSON line per decision", len(open(log).read().strip().splitlines()) == s['entries'])
    check("log shows the latest decision per ticket", s['latest']['41249']['action'] == 'escalate')

    # ---- documents and attachments
    import csv
    dv = call('/api/process?id=41259&ai=0')[1]; dd = dv['documents']['documents']
    check("process returns found documents and a 'who should handle this' route", len(dd) >= 1 and dv['result']['route']['team'])
    did = dd[0]['id']
    with urllib.request.urlopen(f'http://127.0.0.1:{PORT}/api/doc?ticket_id=41259&id={did}') as r:
        body = r.read(); ctype = r.headers['Content-Type']
    check("document endpoint serves a PDF for a document found for that ticket", ctype == 'application/pdf' and body.startswith(b'%PDF'))
    try: urllib.request.urlopen(f'http://127.0.0.1:{PORT}/api/doc?ticket_id=41249&id=w9:3016'); got = 200
    except urllib.error.HTTPError as e: got = e.code
    check("document endpoint refuses a document that was not found for that ticket (404)", got == 404)
    c, r = rv(41259, 'approve', attachments=[did]); check("approve with an allowed attachment -> 200, attachment logged, still not sent", c == 200 and r['entry']['attachments'][0]['id'] == did and r['entry']['sent'] is False)
    c, r = rv(41259, 'approve', attachments=['w9:3016']); check("approve with an attachment not found for this ticket -> 409", c == 409)
    c, r = rv(41448, 'approve', checklist={'facts': True, 'limits': True, 'senior': True}, attachments=[did]); check("attachments on a priority holding reply -> 409", c == 409)
    c, r = rv(41252, 'approve', attachments=[did]); check("attachments on a no-draft ticket never get that far (409)", c == 409)
    v = next(x for x in csv.DictReader(open(os.path.join(DATA, 'vendors.csv'))) if x['authorizedContacts'])
    cust = {'sender': v['authorizedContacts'].split(';')[0], 'subject': 'W-9', 'body': 'Hello, please confirm you have our W-9 on file. Thanks.'}
    pv = call('/api/custom', dict(cust, ai=False))[1]
    check("custom ticket asking for a W-9 retrieves it as SENSITIVE", any(x['type'] == 'w9' and x['sensitive'] for x in pv['documents']['documents']))
    def rvc(**kw):
        b = dict(ticket_id=0, custom=cust, action='approve', reviewer=who, shown_output_type=pv['result']['output_type'], shown_text=pv['result']['text'], final_text=pv['result']['text'], checklist=CK)
        b.update(kw); return call('/api/review', b)
    c, r = rvc(attachments=['w9:' + v['internalId']]); check("sensitive attachment without the extra confirmation -> 409", c == 409)
    c, r = rvc(attachments=['w9:' + v['internalId']], sensitive_ack=True); check("sensitive attachment with the confirmation -> 200", c == 200 and r['entry']['attachments'])
    try: urllib.request.urlopen(f'http://127.0.0.1:{PORT}/api/doc?ticket_id=0&id=w9:{v["internalId"]}'); got = 200
    except urllib.error.HTTPError as e: got = e.code
    check("custom-ticket document preview works for a document found for it", got == 200)
finally:
    srv.terminate()
print(f"\n{ok} passed, {fail} failed"); sys.exit(1 if fail else 0)
