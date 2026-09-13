"""Ties the pieces together. Plain functions (no web framework) so the whole flow
stays unit-testable; service.py and cron just call into these.

Sarvam is asynchronous, so a call has two halves:
    dispatch_*  -> dial, remember attempt_id -> client
    record_result -> webhook arrives, extract outcome, schedule the next step

Daily flow:
    parse latest CSV -> callable clients
    build_call_list (respects promises/retries/handoffs) -> due today
    [approval gate — caller passes only the approved subset]
    dispatch_batch(...)            ... later ...  record_result(...) per webhook
"""
from __future__ import annotations
import os
import uuid
from dataclasses import dataclass
from datetime import date, datetime, time

import agent
import extract
import parse
import schedule as s
import voice
from store import Store

# calling window (India), local time
CALL_START = time(9, 0)
CALL_END = time(21, 0)


def within_calling_hours(now: datetime | None = None) -> bool:
    now = now or datetime.now()
    return CALL_START <= now.time() <= CALL_END


@dataclass
class CallReport:
    """Result of a completed call (built when the webhook lands)."""
    name: str
    outcome: str
    next_status: str
    next_date: date | None
    alert: bool
    transcript: str


def due_today(csv_path: str, store: Store, today: date) -> list:
    callable_, _ = parse.split_callable(parse.parse(csv_path))
    return s.build_call_list(callable_, store.schedule_state(), today)


# ------------------------------------------------------------------ half 1: dial
def dispatch_one(due, provider: voice.Provider, store: Store, today: date,
                 webhook_url: str = "") -> str:
    """Start one call. Returns the provider's attempt_id."""
    rendered = agent.render(agent.context_from_due(due))
    # Correlation id. It goes in webhook metadata ONLY — Sarvam echoes metadata
    # back untouched, and rejects any agent_variable not declared on the agent.
    call_ref = uuid.uuid4().hex[:12]
    req = voice.CallRequest(
        to_number=_e164(due.phone),
        variables=rendered["variables"],
        first_message=rendered["first_message"],
        webhook_url=webhook_url or os.getenv("SARVAM_WEBHOOK_URL", ""),
        metadata={"client_name": due.name, "attempt_no": due.attempt_no, "call_ref": call_ref},
    )
    attempt_id = provider.start_call(req)
    store.mark_dispatched(attempt_id, due.name, due.phone, due.attempt_no, today,
                          call_ref=call_ref)
    return attempt_id


def dispatch_batch(due_calls, provider: voice.Provider, store: Store, today: date,
                   webhook_url: str = "") -> list[str]:
    """Dial an approved batch. Caller is responsible for the approval gate."""
    return [dispatch_one(d, provider, store, today, webhook_url) for d in due_calls]


# -------------------------------------------------------------- half 2: webhook
def record_result(result: voice.CallResult, store: Store, today: date) -> CallReport | None:
    """Called when the provider reports a finished call. None if we don't know it."""
    p = store.take_pending(attempt_id=result.attempt_id,
                           call_ref=str(result.metadata.get("call_ref") or ""))
    if p is None:
        return None                     # unknown/duplicate webhook — ignore safely
    oc = _outcome_of(result, today)
    na = store.record_outcome(p["name"], p["phone"], oc.outcome, p["attempt_no"], today,
                              promise_date=oc.promise_date, transcript=result.transcript)
    return CallReport(name=p["name"], outcome=oc.outcome, next_status=na.status,
                      next_date=na.next_date, alert=oc.outcome in s.ALERT_FLAGS,
                      transcript=result.transcript)


def _outcome_of(result: voice.CallResult, today: date) -> extract.Outcome:
    """Trust the agent's own disposition when it gives one; else read the transcript.

    Sarvam returns call_disposition / promise_to_pay_date in output_agent_variables,
    which beats keyword-matching messy Hindi. Transcript extraction stays the
    fallback so an unrecognised (or missing) disposition can't drop the call.
    """
    mapped = extract.from_disposition(result.disposition)
    if mapped is None:
        return extract.extract(result.transcript, result.answered, today)
    promise = None
    if mapped == s.PROMISED:
        promise = extract.promise_from_text(result.promise_raw, today)
        if promise is None:
            # agent said "promise" but gave no parseable span — treat as no date
            return extract.Outcome(s.REACHED_NO_DATE, note=f"disposition={result.disposition!r}")
    return extract.Outcome(mapped, promise_date=promise,
                           note=f"disposition={result.disposition!r}")


def _e164(phone: str) -> str:
    """Softcon stores bare 10-digit mobiles; telephony wants +91XXXXXXXXXX."""
    p = "".join(ch for ch in phone if ch.isdigit())
    if len(p) == 10:
        return "+91" + p
    if len(p) == 12 and p.startswith("91"):
        return "+" + p
    return "+" + p
