"""Follow-up decision rules (pure) + today's call-list builder.

Kept free of I/O so the rules are testable without a DB or a phone provider.
An outcome from a call maps to "when (if ever) do we call this client next".
"""
from __future__ import annotations
from dataclasses import dataclass
from datetime import date, timedelta

# tunables
NO_DATE_CALLBACK_DAYS = 7   # talked but gave no date -> call back in a week
PROMISE_BUFFER_DAYS = 1     # promised date + this -> call the day after
RETRY_GAP_DAYS = 1          # no-answer -> try again next day
MAX_ATTEMPTS = 3            # after this many no-answers, hand to staff

# call outcomes
PROMISED = "promised"            # gave a promise_date
REACHED_NO_DATE = "reached_no_date"
NO_ANSWER = "no_answer"          # incl. busy / voicemail left
DISPUTED = "disputed"            # -> immediate alert
WANTS_HUMAN = "wants_human"      # -> note + alert, no transfer
CLAIMS_PAID = "claims_paid"      # -> drop; next export confirms
WRONG_NUMBER = "wrong_number"
REFUSED = "refused"

# statuses we store per client
SCHEDULED = "scheduled"  # will be auto-called again on next_date
HANDOFF = "handoff"      # stop auto-calling, staff handles (flag says why)
DONE = "done"            # nothing more to do (paid claim; export will confirm)


@dataclass
class NextAction:
    status: str
    next_date: date | None
    flag: str | None = None   # reason for handoff, or None


def next_action(outcome: str, today: date, promise_date: date | None = None,
                attempt_no: int = 1) -> NextAction:
    if outcome == PROMISED and promise_date:
        return NextAction(SCHEDULED, promise_date + timedelta(days=PROMISE_BUFFER_DAYS))
    if outcome in (PROMISED, REACHED_NO_DATE):  # promised w/o a date == no date
        return NextAction(SCHEDULED, today + timedelta(days=NO_DATE_CALLBACK_DAYS))
    if outcome == NO_ANSWER:
        if attempt_no < MAX_ATTEMPTS:
            return NextAction(SCHEDULED, today + timedelta(days=RETRY_GAP_DAYS))
        return NextAction(HANDOFF, None, "no_answer_max")
    if outcome == CLAIMS_PAID:
        return NextAction(DONE, None, "claims_paid")
    if outcome in (DISPUTED, WANTS_HUMAN, WRONG_NUMBER, REFUSED):
        return NextAction(HANDOFF, None, outcome)
    raise ValueError(f"unknown outcome: {outcome!r}")


ALERT_FLAGS = {DISPUTED, WANTS_HUMAN}  # fire an immediate alert to the owner


@dataclass
class DueCall:
    name: str
    phone: str
    total_outst: float
    bill_count: int
    oldest_due_days: int | None
    tone_tier: str
    attempt_no: int


def build_call_list(callable_clients, schedule_state: dict, today: date) -> list[DueCall]:
    """callable_clients: parse.Client with .callable True (still owes, has mobile).
    schedule_state: {name: {"status","next_date","attempt_no"}} from the store.
    Returns clients due to be called today (respecting promises/retries/handoffs).
    """
    due = []
    for c in callable_clients:
        st = schedule_state.get(c.name)
        if st is None:
            attempt_no = 1
        elif st["status"] in (HANDOFF, DONE):
            continue  # staff owns it / resolved
        elif st["next_date"] and st["next_date"] > today:
            continue  # scheduled for later
        else:
            attempt_no = st["attempt_no"] + 1
        due.append(DueCall(
            name=c.name, phone=c.mobiles[0], total_outst=c.total_outst,
            bill_count=c.bill_count, oldest_due_days=c.oldest_due_days,
            tone_tier=c.tone_tier, attempt_no=attempt_no,
        ))
    return due


if __name__ == "__main__":
    from datetime import date as _d
    # tiny demo of the rule table
    t = _d(2026, 9, 5)
    for oc, pd in [(PROMISED, _d(2026, 9, 20)), (REACHED_NO_DATE, None),
                   (NO_ANSWER, None), (DISPUTED, None), (CLAIMS_PAID, None)]:
        print(oc, "->", next_action(oc, t, pd))
