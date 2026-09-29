"""A short briefing on earlier calls, handed to the agent as {{call_history}} before each call.

So the agent can say what a person would: "last week you said you'd pay in five days, that date
has passed", or "we've been following up for three weeks now". Built from our own database
(call_attempts + promises) over the last HISTORY_WINDOW_DAYS, so an old, settled episode doesn't
colour a fresh one. Figures are English words, like everything else the agent says.

    python3 history.py      # self-check
"""
from __future__ import annotations
from datetime import date, datetime

import spoken

FIRST_CALL = "This is the first call to this customer about these payments."

# what the customer said, for outcomes other than a promise (which gets its own sentence)
_SAID = {
    "reached_no_date": "they did not give a payment date",
    "claims_paid": "they said they had already paid and were asked to send their ledger",
    "disputed": "they raised a question about the amount",
    "wants_human": "they asked to speak to someone from Aura Clothing",
    "wrong_number": "the person who answered said it was a wrong number",
    "refused": "they did not commit to a payment",
}


def _day(ts: str) -> date:
    return datetime.fromisoformat(ts).date()


def build(attempts: list[dict], promises: list[dict], today: date) -> str:
    """attempts: earlier COMPLETED calls, oldest first (dialed_at, outcome, promise_date, summary).
    promises: promises made in the same window (promised_date, status)."""
    if not attempts:
        return FIRST_CALL

    def ago(ts: str) -> str:
        return spoken.ago((today - _day(ts)).days)

    n = len(attempts)
    lines = [f"We first called about these payments {ago(attempts[0]['dialed_at'])}; "
             f"this is call number {spoken.number(n + 1)}."]

    reached = [a for a in attempts if a.get("outcome") and a["outcome"] != "no_answer"]
    if not reached:
        lines.append("They did not pick up the last call." if n == 1 else "They did not pick up any earlier call.")
        return " ".join(lines)

    last = reached[-1]
    if last["outcome"] == "promised" and last.get("promise_date"):
        promised = _day(last["promise_date"])
        within = (promised - _day(last["dialed_at"])).days
        lines.append(f"In the last conversation, {ago(last['dialed_at'])}, they promised to pay "
                     f"{spoken.within(within)}.")
        if promised < today:
            lines.append(f"That date passed {spoken.ago((today - promised).days)} and our records "
                         "do not show the payment yet.")
    else:
        lines.append(f"In the last conversation, {ago(last['dialed_at'])}, "
                     f"{_SAID.get(last['outcome'], 'no clear answer was given')}.")

    unanswered_since = sum(1 for a in attempts if a["dialed_at"] > last["dialed_at"])
    if unanswered_since:
        calls = "the call" if unanswered_since == 1 else f"{spoken.number(unanswered_since)} calls"
        lines.append(f"They did not pick up {calls} after that.")

    missed = sum(1 for p in promises if p["status"] == "broken"
                 or (p["status"] == "open" and _day(p["promised_date"]) < today))
    if missed >= 2:
        lines.append(f"They have now missed {spoken.number(missed)} promised payment dates.")

    if last.get("summary"):
        lines.append(f"Summary of that conversation: {last['summary'].strip()[:240]}")
    return " ".join(lines)


if __name__ == "__main__":
    T = date(2026, 9, 29)
    assert build([], [], T) == FIRST_CALL

    once = build([{"dialed_at": "2026-09-26T11:00:00", "outcome": "no_answer"}], [], T)
    assert once == ("We first called about these payments three days ago; this is call number two. "
                    "They did not pick up the last call."), once

    calls = [
        {"dialed_at": "2026-09-08T11:00:00", "outcome": "reached_no_date"},
        {"dialed_at": "2026-09-21T15:30:00", "outcome": "promised", "promise_date": "2026-09-26",
         "summary": "Customer said stock was stuck and asked for a few days."},
        {"dialed_at": "2026-09-27T12:00:00", "outcome": "no_answer"},
    ]
    promises = [{"promised_date": "2026-09-15", "status": "broken"},
                {"promised_date": "2026-09-26", "status": "open"}]
    text = build(calls, promises, T)
    for expected in ("first called about these payments three weeks ago; this is call number four.",
                     "In the last conversation, eight days ago, they promised to pay within five days.",
                     "That date passed three days ago and our records do not show the payment yet.",
                     "They did not pick up the call after that.",
                     "They have now missed two promised payment dates.",
                     "Summary of that conversation: Customer said stock was stuck"):
        assert expected in text, (expected, text)

    promise_ahead = build([{"dialed_at": "2026-09-28T10:00:00", "outcome": "promised",
                            "promise_date": "2026-10-02"}], [], T)
    assert "yesterday, they promised to pay within four days." in promise_ahead
    assert "passed" not in promise_ahead                       # not due yet: nothing to chase

    dispute = build([{"dialed_at": "2026-09-01T10:00:00", "outcome": "disputed"}], [], T)
    assert "they raised a question about the amount" in dispute
    paid = build([{"dialed_at": "2026-09-20T10:00:00", "outcome": "claims_paid"}], [], T)
    assert "already paid and were asked to send their ledger" in paid
    assert not any(ch.isdigit() for ch in text + dispute)      # figures only as words
    print("OK  call-history briefing")
