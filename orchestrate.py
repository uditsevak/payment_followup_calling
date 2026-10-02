"""Start one queued call, and record its result when Sarvam's webhook arrives.

Plain functions over a db connection. worker.py (batches), dial.py and app.py call these.
"""
from __future__ import annotations
import os
import re
import uuid
from datetime import date, datetime

import requests

import config
import db
import extract
import history
import schedule as s
import spoken
import voice


# The prompt and greeting live in Sarvam; our only job is the per-call variables below.
# {{tone_instruction}} text for each age bucket's tone (config.BUCKETS).
TONES = {
    "reminder": "Warm and polite. The payment is recently past due; this is a friendly reminder. "
                "Assume good intent.",
    "firm": "Clear and direct. The payment is meaningfully overdue. Professional but insistent.",
    "escalated": "Serious and businesslike. The payment is long overdue and needs a firm commitment.",
    "final": "Very serious and businesslike. This is over a year overdue and must be resolved now. "
             "Still respectful at all times.",
}


def salesperson_name(raw: str | None) -> str:
    """ "MR.PRADEEP RAUT" -> "Pradeep Raut": who the customer sends their ledger to."""
    name = re.sub(r"^(MR|MRS|MS|SHRI|SMT)\b\.?\s*", "", (raw or "").strip(), flags=re.I)
    return name.title() if name and name.upper() != "UNKNOWN" else "the Aura Clothing office"


def call_variables(conn, row: dict, test_mode: bool, now: datetime | None = None) -> dict:
    """The variables Sarvam's agent gets for this call. Names must match the agent's variables.

    Figures are English words, never digits (spoken.py); call_history is a briefing on
    earlier calls (history.py). Test calls only see test history.
    """
    now = now or datetime.now()
    attempts, promises = db.call_history(conn, row["party_id"], test_mode, now, config.HISTORY_WINDOW_DAYS)
    return {
        "customer_name": row["display_name"].title(),
        "outstanding_amount": spoken.rupees(row["collectable_amount"] or 0),
        "bill_count": spoken.number(row["overdue_bill_count"] or 0),
        "oldest_days": spoken.duration(row["oldest_days"]),
        "tone_instruction": TONES.get(row["tone"], TONES["reminder"]),
        "call_history": history.build(attempts, promises, now.date()),
        "salesperson_name": salesperson_name(row["salesperson"]),
    }


def dispatch(conn, attempt: dict, provider: voice.Provider, test_number: str,
             webhook_url: str | None = None) -> str:
    """Dial a queued attempt; returns Sarvam's attempt_id.

    test_number: "" for a real call, otherwise every call goes to that number.
    Raises on failure (the attempt is marked failed first).
    """
    rows = db.current_rows(conn, attempt["party_id"])
    if not rows:
        raise ValueError("party is not in the current export")
    row = rows[0]
    number = test_number or row["primary_phone"]
    if not number:
        raise ValueError("party has no dialable phone")

    variables = call_variables(conn, row, test_mode=bool(test_number))
    call_ref = uuid.uuid4().hex[:12]
    req = voice.CallRequest(
        to_number=e164(number),
        variables=variables,
        webhook_url=os.getenv("SARVAM_WEBHOOK_URL", "") if webhook_url is None else webhook_url,
        # Sarvam echoes metadata back untouched; call_ref lets the webhook find this attempt
        metadata={"call_ref": call_ref, "attempt": attempt["id"], "party_id": row["party_id"],
                  "test": bool(test_number)},
    )
    db.mark_attempt(conn, attempt["id"], status="dialing", call_ref=call_ref, dialed_number=req.to_number,
                    test_mode=int(bool(test_number)), variables=variables,
                    dialed_at=datetime.now().isoformat(timespec="seconds"))
    try:
        attempt_id = provider.start_call(req)
    except Exception as e:
        db.mark_attempt(conn, attempt["id"], status="failed", error=str(e)[:2000],
                        completed_at=datetime.now().isoformat(timespec="seconds"))
        raise
    db.mark_attempt(conn, attempt["id"], attempt_id=attempt_id)
    return attempt_id


def record_webhook(conn, payload: dict, now: datetime | None = None) -> dict | None:
    """Store a finished call. None = not a call we placed. Safe against Sarvam's retries."""
    now = now or datetime.now()
    result = voice.parse_sarvam_webhook(payload)
    att = db.find_attempt(conn, attempt_id=result.attempt_id,
                          call_ref=str(result.metadata.get("call_ref") or ""))
    if att is None:
        return None

    oc = outcome_of(result, now.date())
    transcript = [{"role": t.get("role"), "en": t.get("en_text"), "indic": t.get("indic_text")}
                  for t in payload.get("interaction_transcript") or [] if isinstance(t, dict)]
    # atomic: a retried delivery finds the attempt already completed and changes nothing
    first_delivery = db.mark_attempt(
        conn, att["id"], only_if_status=("dialing", "no_result", "failed"),
        status="completed", attempt_id=att["attempt_id"] or result.attempt_id or None,
        outcome=oc.outcome, disposition=result.disposition,
        promise_date=oc.promise_date.isoformat() if oc.promise_date else None,
        summary=result.summary, transcript=transcript, call_status=result.status,
        duration=result.duration, cost=db.call_cost(result.duration), raw_payload=payload,
        completed_at=now.isoformat(timespec="seconds"))
    party = db.get_party(conn, att["party_id"])
    report = {"duplicate": not first_delivery, "attempt": att["id"], "party_id": att["party_id"],
              "party": party["display_name"], "outcome": oc.outcome, "promise_date": oc.promise_date,
              "alert": oc.outcome in s.ALERT_FLAGS, "test_mode": bool(att["test_mode"])}
    if not first_delivery:
        return report

    test = bool(att["test_mode"])
    if oc.outcome == s.PROMISED and oc.promise_date:
        snap = db.snapshot_for(conn, att["import_id"], att["party_id"])
        db.create_promise(conn, att["party_id"], att["id"], oc.promise_date,
                          snap["collectable_amount"] if snap else 0.0, test)
    if not test:  # a test call to our own phone must never hold or flag the real party
        note = f"{s.label(oc.outcome)} on call of {now:%d %b %Y}"
        if oc.outcome == s.CLAIMS_PAID:
            note = (f"Says already paid (call of {now:%d %b %Y}). Asked to send their ledger to "
                    f"{salesperson_name(party['salesperson'])}. Check it against Softcon, then clear the hold.")
        if oc.outcome == s.DISPUTED:
            db.update_party(conn, att["party_id"], disputed=1, hold_reason=note)
        elif oc.outcome in s.HOLD_OUTCOMES:
            db.update_party(conn, att["party_id"], manual_hold=1, hold_reason=note)
    return report


def outcome_of(result: voice.CallResult, today: date) -> extract.Outcome:
    """Trust the agent's own disposition when it gives one; else read the transcript."""
    mapped = extract.from_disposition(result.disposition)
    if mapped is None:
        return extract.extract(result.transcript_en or result.transcript, result.answered, today)
    if mapped != s.PROMISED:
        return extract.Outcome(mapped, note=f"disposition={result.disposition!r}")
    promise = extract.promise_from_text(result.promise_raw, today)
    if promise is None:
        # "promise" with no parseable span: treat as no date
        return extract.Outcome(s.REACHED_NO_DATE, note=f"disposition={result.disposition!r}")
    return extract.Outcome(s.PROMISED, promise_date=promise, note=f"disposition={result.disposition!r}")


def webhook_problem(url: str) -> str | None:
    """Why a call's result would NOT reach the app, or None if the webhook is reachable.

    The call still connects when this is wrong; only the result is lost. Check before dialling.
    """
    if not url:
        return "SARVAM_WEBHOOK_URL is empty"
    if "xxxx" in url:
        return "SARVAM_WEBHOOK_URL is still the placeholder from .env.example"
    if not url.endswith("/webhook/sarvam"):
        return "SARVAM_WEBHOOK_URL must end with /webhook/sarvam"
    health = url[: -len("/webhook/sarvam")] + "/health"
    try:
        r = requests.get(health, timeout=8, headers={"ngrok-skip-browser-warning": "true"})
        if not (r.ok and "application/json" in r.headers.get("content-type", "") and r.json().get("ok")):
            return f"{health} is not this app (HTTP {r.status_code}); is app.py running behind that ngrok URL?"
    except requests.RequestException as e:
        return f"cannot reach {health} ({e.__class__.__name__}); is ngrok running, and is that its current URL?"
    return None


def e164(phone: str) -> str:
    """Softcon stores bare 10-digit mobiles; telephony wants +91XXXXXXXXXX."""
    p = "".join(ch for ch in phone if ch.isdigit())
    if len(p) == 10:
        return "+91" + p
    if len(p) == 12 and p.startswith("91"):
        return "+" + p
    return "+" + p
