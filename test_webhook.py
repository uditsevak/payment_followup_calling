"""Self-check for parsing Sarvam's real end-of-call webhook.
Field names/shape captured from an actual call on 2026-09-13.
Run: python3 test_webhook.py"""
import os, sys
if not os.path.exists("sample_outstanding.csv"):
    print("SKIP  needs the real Softcon export (gitignored, not in the repo)")
    sys.exit(0)

import os, tempfile
from datetime import date, timedelta
import orchestrate, voice, extract
import schedule as s
from store import Store

T = date(2026, 9, 13)

# Trimmed copy of a REAL Sarvam payload (values scrubbed, structure verbatim).
REAL = {
    "attempt_id": "00000000-0000-0000-0000-000000000000",
    "status": "connected",
    "duration": 58.9,
    "failure_reason": None,
    "recording_url": None,
    "channel_info": {"channel_type": "v2v", "agent_phone_number": "+910000000000"},
    "final_agent_variables": {"customer_name": "Test Shop", "bill_count": "4"},
    "output_agent_variables": {
        "call_summary": "Customer committed to paying within three days.",
        "call_disposition": "Promise to Pay",
        "promise_to_pay_date": "3 days",
    },
    "webhook_config": {"url": "https://x/webhook/sarvam",
                       "metadata": {"client_name": "TEST SHOP", "attempt_no": 1,
                                    "call_ref": "8c91996d9d1d", "test": True}},
    "interaction_transcript": [
        {"role": "agent", "en_text": "Hello, am I speaking with Test Shop ji?",
         "indic_text": "नमस्ते, क्या मेरी बात Test Shop जी से हो रही है?"},
        {"role": "user", "en_text": "Yes", "indic_text": "हाँ हाँ।"},
        {"role": "user", "en_text": "three days", "indic_text": "तीन दिन, तीन दिन में।"},
    ],
}

r = voice.parse_sarvam_webhook(REAL)
assert r.attempt_id == "00000000-0000-0000-0000-000000000000"   # top-level, not "call_id"
assert r.answered and r.status == "connected"
assert r.disposition == "Promise to Pay" and r.promise_raw == "3 days"
assert r.metadata["call_ref"] == "8c91996d9d1d"
assert "तीन दिन" in r.transcript and "[user]" in r.transcript.replace("[user ]", "[user]")
assert round(r.duration) == 59

# disposition mapping beats transcript guessing
assert extract.from_disposition("Promise to Pay") == s.PROMISED
assert extract.from_disposition("Already Paid") == s.CLAIMS_PAID
assert extract.from_disposition("Dispute Raised") == s.DISPUTED
assert extract.from_disposition("Wrong Number") == s.WRONG_NUMBER
assert extract.from_disposition("Refused to Pay") == s.REFUSED
assert extract.from_disposition("Callback Requested") == s.WANTS_HUMAN
assert extract.from_disposition("Something Unheard Of") is None   # -> falls back
assert extract.promise_from_text("3 days", T) == date(2026, 9, 16)

# end to end: dispatch, then feed the real payload back in
db = Store(os.path.join(tempfile.mkdtemp(), "t.db"))
due = orchestrate.due_today("sample_outstanding.csv", db, T)[0]
p = voice.MockProvider()
aid = orchestrate.dispatch_one(due, p, db, T)
payload = {**REAL, "attempt_id": aid}
rep = orchestrate.record_result(voice.parse_sarvam_webhook(payload), db, T)
assert rep.outcome == s.PROMISED
assert rep.next_date == T + timedelta(days=4)      # promised 3 days -> +1 buffer
assert not rep.alert

# correlation still works when attempt_id is unknown but metadata carries call_ref
db2 = Store(os.path.join(tempfile.mkdtemp(), "t2.db"))
due2 = orchestrate.due_today("sample_outstanding.csv", db2, T)[0]
p2 = voice.MockProvider()
orchestrate.dispatch_one(due2, p2, db2, T)
ref = p2.sent[-1].metadata["call_ref"]
payload2 = {**REAL, "attempt_id": "not-a-known-id",
            "webhook_config": {"metadata": {"call_ref": ref}}}
assert orchestrate.record_result(voice.parse_sarvam_webhook(payload2), db2, T) is not None

# a failed call with no transcript is a no-answer, not a crash
dead = {"attempt_id": "x", "status": "failed", "interaction_transcript": [],
        "output_agent_variables": {}}
rd = voice.parse_sarvam_webhook(dead)
assert not rd.answered
assert extract.extract(rd.transcript, rd.answered, T).outcome == s.NO_ANSWER

print("OK  real Sarvam webhook parsed: disposition + promise + correlation")
