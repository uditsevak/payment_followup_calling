"""Call outcomes, and whether a party may be called right now.

snapshot.py decides what the export alone says (no phone, nothing overdue, amount
thresholds). This module adds what changes between imports: phones staff added, staff
flags, snooze, calls in flight, cooldown, pending promises, and the attempt cap.
"""
from __future__ import annotations
from datetime import date, datetime, timedelta

import config

# Call outcomes. extract.py maps Sarvam's disposition / the transcript onto these.
PROMISED = "promised"
REACHED_NO_DATE = "reached_no_date"
NO_ANSWER = "no_answer"
DISPUTED = "disputed"
WANTS_HUMAN = "wants_human"
CLAIMS_PAID = "claims_paid"
WRONG_NUMBER = "wrong_number"
REFUSED = "refused"

ALERT_FLAGS = {DISPUTED, WANTS_HUMAN}                         # staff should look now
HOLD_OUTCOMES = {WANTS_HUMAN, WRONG_NUMBER, REFUSED, CLAIMS_PAID}  # bot stops until staff clears the hold

_PHONE_REASONS = ("no_phone", "landline_only")
_COUNTED = {"dialing", "completed", "no_result"}              # reached the phone network
_IN_FLIGHT = {"queued", "dialing"}

REASON_LABELS = {
    "no_phone": "No phone number",
    "landline_only": "Landline only (can't be dialled)",
    "not_yet_due": "Nothing past the credit term",
    "owes_customer": "We owe them (negative balance)",
    "below_threshold": f"Under ₹{config.MIN_COLLECTABLE:,.0f} collectable",
    "high_value": f"Over ₹{config.HIGH_VALUE_THRESHOLD:,.0f}: owner calls personally",
    "do_not_call": "Do not call",
    "manual_hold": "On hold",
    "disputed": "Disputed",
    "snoozed": "Snoozed",
    "in_progress": "Call queued or in progress",
    "recent_attempt": f"Called in the last {config.COOLDOWN_DAYS} days",
    "callback_later": f"Gave no date: calling back after {config.NO_DATE_CALLBACK_DAYS} days",
    "promise_pending": "Promised date not reached",
    "attempts_exhausted": f"{config.ATTEMPT_CAP} attempts in {config.ATTEMPT_WINDOW_DAYS} days",
    "not_in_current_export": "Not in the latest export",
    "outside_calling_hours": "Outside calling hours",
    "cancelled": "Batch cancelled",
    "app restarted": "App restarted before this call",
    "balance_used_up": "Balance used up: add money to continue",
    "balance_unknown": "Balance couldn't be checked (internet, or the top-ups setting on Render)",
}


def label(reason: str) -> str:
    return REASON_LABELS.get(reason, reason.replace("_", " "))


def effective_reasons(row: dict, attempts: list[dict], promises: list[dict], now: datetime,
                      ignore_attempt_id: int | None = None) -> list[str]:
    """Exclusion reasons for a current party row. Empty list = callable.

    row: party + snapshot columns. attempts: this party's recent/in-flight attempts.
    promises: this party's open, non-test promises.
    """
    today = now.date()
    reasons = [r for r in (row.get("exclusion_reasons") or []) if r not in _PHONE_REASONS]

    # phones can change between imports (staff add a mobile), so re-derive from the party
    if not row.get("phones"):
        reasons.insert(0, "no_phone")
    elif not row.get("primary_phone"):
        reasons.insert(0, "landline_only")

    reasons += [flag for flag in ("do_not_call", "manual_hold", "disputed") if row.get(flag)]
    if row.get("snooze_until") and date.fromisoformat(row["snooze_until"]) > today:
        reasons.append("snoozed")

    if any(a["status"] in _IN_FLIGHT and a["id"] != ignore_attempt_id for a in attempts):
        reasons.append("in_progress")

    # test-mode calls never count against a real party
    real = [a for a in attempts if not a["test_mode"] and a["status"] in _COUNTED and a.get("dialed_at")]
    last = max(real, key=lambda a: a["dialed_at"], default=None)
    if last:
        dialed = datetime.fromisoformat(last["dialed_at"])
        if last.get("outcome") == REACHED_NO_DATE and dialed > now - timedelta(days=config.NO_DATE_CALLBACK_DAYS):
            reasons.append("callback_later")
        elif dialed > now - timedelta(days=config.COOLDOWN_DAYS):
            reasons.append("recent_attempt")

    if any(date.fromisoformat(p["promised_date"]) + timedelta(days=config.PROMISE_BUFFER_DAYS) > today
           for p in promises):
        reasons.append("promise_pending")

    window_start = now - timedelta(days=config.ATTEMPT_WINDOW_DAYS)
    if sum(1 for a in real if datetime.fromisoformat(a["dialed_at"]) > window_start) >= config.ATTEMPT_CAP:
        reasons.append("attempts_exhausted")
    return reasons


def within_calling_hours(now: datetime | None = None) -> bool:
    now = now or datetime.now()
    return config.CALL_START_HOUR <= now.hour < config.CALL_END_HOUR
