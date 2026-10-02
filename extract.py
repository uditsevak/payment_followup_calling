"""Transcript -> structured outcome. Provider-independent by design.

The agent's own disposition (from Sarvam's webhook) is used first; this keyword
pass over the transcript is the fallback when the disposition is missing or unknown.
ponytail: keyword heuristic for messy real speech; upgrade path is one LLM call.
"""
from __future__ import annotations
import re
from dataclasses import dataclass
from datetime import date, timedelta

import schedule as s

# Cue words per outcome (lowercased match). The fallback reads Sarvam's English transcript
# (en_text), with romanised Hindi kept for transcripts that only come back romanised.
_PAID = ("already paid", "have paid", "has been paid", "payment is done", "payment done", "paid it",
         "payment kar diya", "kar diya tha", "paid kar")
_DISPUTE = ("wrong amount", "amount is wrong", "amount is not correct", "incorrect amount", "don't owe",
            "do not owe", "itna amount nahi", "hisaab galat", "nahi banta")
_HUMAN = ("talk to the owner", "speak to the owner", "talk to someone", "speak to someone", "manager",
          "owner se baat", "kisi se baat", "baat karao", "unse baat")
_WRONG = ("wrong number", "no such shop", "galat number", "aisa koi shop")


@dataclass
class Outcome:
    outcome: str
    promise_date: date | None = None
    note: str = ""


# Sarvam's agent reports its own disposition string. Match loosely (case/spacing
# vary) and fall through to transcript extraction for anything unrecognised.
_DISPOSITIONS = (
    # negatives first: Sarvam really sent "Payment Promise Not Obtained", which contains "promise"
    ("not obtained", s.REACHED_NO_DATE), ("no promise", s.REACHED_NO_DATE),
    ("promise not", s.REACHED_NO_DATE), ("no commitment", s.REACHED_NO_DATE),
    ("not committed", s.REACHED_NO_DATE), ("no date", s.REACHED_NO_DATE),
    ("promise", s.PROMISED),
    ("already paid", s.CLAIMS_PAID), ("claims paid", s.CLAIMS_PAID), ("paid", s.CLAIMS_PAID),
    ("dispute", s.DISPUTED),
    ("wrong number", s.WRONG_NUMBER), ("wrong person", s.WRONG_NUMBER),
    ("refus", s.REFUSED), ("hostile", s.REFUSED),
    # "busy, call me later" is not a request for a person: no hold, retry after the no-date wait
    ("callback", s.REACHED_NO_DATE), ("call back", s.REACHED_NO_DATE), ("call later", s.REACHED_NO_DATE),
    ("busy", s.REACHED_NO_DATE),
    ("human", s.WANTS_HUMAN), ("owner", s.WANTS_HUMAN), ("someone else", s.WANTS_HUMAN),
    ("no answer", s.NO_ANSWER), ("not connected", s.NO_ANSWER), ("no response", s.NO_ANSWER),
)


def from_disposition(disposition: str) -> str | None:
    """Map the agent's own disposition to our outcome. None = unrecognised."""
    d = " ".join(disposition.lower().replace("_", " ").split())
    if not d:
        return None
    for needle, outcome in _DISPOSITIONS:
        if needle in d:
            return outcome
    return None


def promise_from_text(text: str, today: date) -> date | None:
    """Parse a promise span like '3 days' / 'paanch din' into a date."""
    return _promise_date(text.lower(), today)


def extract(transcript: str, answered: bool, today: date) -> Outcome:
    if not answered or not transcript.strip():
        return Outcome(s.NO_ANSWER)
    t = transcript.lower()
    if any(k in t for k in _WRONG):
        return Outcome(s.WRONG_NUMBER)
    if any(k in t for k in _PAID):
        return Outcome(s.CLAIMS_PAID)
    if any(k in t for k in _HUMAN):
        return Outcome(s.WANTS_HUMAN)
    # dispute cues, but only if not actually a "galat number"
    if any(k in t for k in _DISPUTE):
        return Outcome(s.DISPUTED)
    pd = _promise_date(t, today)
    if pd:
        return Outcome(s.PROMISED, promise_date=pd, note="date parsed from transcript")
    return Outcome(s.REACHED_NO_DATE)


# English number words, and Hindi numerals as speech-to-text romanises them (several spellings).
# ("no" is deliberately absent: in English it is far more often "no" than "nau".)
WORD_NUM = {
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8,
    "nine": 9, "ten": 10, "eleven": 11, "twelve": 12, "fifteen": 15, "twenty": 20, "thirty": 30,
    "a": 1, "an": 1,
    "ek": 1, "do": 2, "teen": 3, "tin": 3, "char": 4, "chaar": 4,
    "paanch": 5, "panch": 5, "pach": 5, "chhe": 6, "che": 6, "chah": 6,
    "saat": 7, "sat": 7, "aath": 8, "ath": 8, "nau": 9,
    "das": 10, "dus": 10, "gyarah": 11, "barah": 12, "terah": 13, "chaudah": 14,
    "pandrah": 15, "pandra": 15, "bees": 20, "bis": 20, "pachees": 25, "pachis": 25,
    "tees": 30, "tis": 30,
}
# time units -> days. "hafte mein" with no number means one week.
UNITS = {"din": 1, "dino": 1, "dinon": 1, "day": 1, "days": 1,
         "hafta": 7, "hafte": 7, "hafton": 7, "saptah": 7, "week": 7, "weeks": 7,
         "mahina": 30, "mahine": 30, "mahino": 30, "month": 30, "months": 30}
MAX_SPAN_DAYS = 180  # sanity cap; anything longer is not a real promise


def _as_number(tok: str) -> int | None:
    if tok.isdigit():
        return int(tok)
    return WORD_NUM.get(tok)


def _span_days(t: str) -> int | None:
    """'paanch din' -> 5, 'do hafte' -> 14, 'das pandrah din' -> 15 (take the later)."""
    toks = re.findall(r"[a-z0-9]+", t)
    best = None
    for i, tok in enumerate(toks):
        factor = UNITS.get(tok)
        if factor is None:
            continue
        nums = [v for back in (1, 2) if i - back >= 0
                and (v := _as_number(toks[i - back])) is not None]
        # a range like "das pandrah din" -> take the later end, calling early annoys
        span = (max(nums) if nums else 1) * factor
        if span <= MAX_SPAN_DAYS:
            best = span if best is None else max(best, span)
    return best


def _promise_date(t: str, today: date) -> date | None:
    """Best-effort relative/absolute date from Hindi speech. LLM does this better.

    We ask clients for a NUMBER OF DAYS (the Sarvam prompt asks for days) because Sarvam's speech
    recognition is weak on calendar dates — so relative spans are the main path
    and "N tareekh" is only the fallback for when they volunteer one anyway.
    """
    span = _span_days(t)
    if span is not None:
        return today + timedelta(days=span)
    on = _calendar_date(t, today)       # "15 October", "2026-10-15", "15/10"
    if on is not None:
        return on
    # whole words only: "kal" must not fire inside a name like "Kalpana"
    if re.search(r"\bparso\b", t) or "day after tomorrow" in t:
        return today + timedelta(days=2)
    if re.search(r"\b(kal|tomorrow)\b", t):   # future context: tomorrow
        return today + timedelta(days=1)
    if re.search(r"\b(aaj|today)\b", t):
        return today
    m = re.search(r"(\d{1,2})\s*(tareekh|tarikh|tarik)", t)  # "20 tareekh"
    if m:
        return _day_of_month(int(m.group(1)), today)
    return None


_MONTHS = {m: i for i, m in enumerate(
    ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"), 1)}


def _calendar_date(t: str, today: date) -> date | None:
    """An explicit date, if Sarvam reports one instead of "N days". Day-first, as in India.

    Only dates from today up to MAX_SPAN_DAYS ahead count; a year-less date that has
    already passed this year means next year.
    """
    found = None
    if m := re.search(r"\b(20\d\d)-(\d{1,2})-(\d{1,2})\b", t):                       # 2026-10-15
        found = (int(m[3]), int(m[2]), int(m[1]))
    elif m := re.search(r"\b(\d{1,2})[/.](\d{1,2})(?:[/.](\d{2,4}))?\b", t):          # 15/10[/2026]
        found = (int(m[1]), int(m[2]), int(m[3]) if m[3] else None)
    elif m := re.search(r"\b(\d{1,2})(?:st|nd|rd|th)?\s+(?:of\s+)?([a-z]{3})[a-z]*\.?(?:\s+(20\d\d))?", t):
        if m[2] in _MONTHS:                                                             # 15 October
            found = (int(m[1]), _MONTHS[m[2]], int(m[3]) if m[3] else None)
    if found is None and (m := re.search(r"\b([a-z]{3})[a-z]*\.?\s+(\d{1,2})(?:st|nd|rd|th)?\b(?:,?\s+(20\d\d))?", t)):
        if m[1] in _MONTHS:                                                             # October 15
            found = (int(m[2]), _MONTHS[m[1]], int(m[3]) if m[3] else None)
    if found is None:
        return None
    day, month, year = found
    if year is not None and year < 100:
        year += 2000
    for y in ([year] if year else [today.year, today.year + 1]):
        try:
            d = date(y, month, day)
        except ValueError:
            return None
        if today <= d <= today + timedelta(days=MAX_SPAN_DAYS):
            return d
    return None


def _day_of_month(day: int, today: date) -> date | None:
    """Interpret 'the Nth' as the next such day (this month, else next)."""
    if not 1 <= day <= 31:
        return None
    y, mo = today.year, today.month
    for _ in range(2):
        try:
            cand = date(y, mo, day)
        except ValueError:
            cand = None
        if cand and cand >= today:
            return cand
        mo += 1
        if mo > 12:
            mo, y = 1, y + 1
    return None


if __name__ == "__main__":
    T = date(2026, 10, 2)
    # dispositions Sarvam actually sent on our test calls
    assert from_disposition("Promise to Pay") == s.PROMISED
    assert from_disposition("Payment Promise Not Obtained") == s.REACHED_NO_DATE
    assert from_disposition("already_paid_dispute") == s.CLAIMS_PAID
    assert from_disposition("Callback Requested") == s.REACHED_NO_DATE   # busy: no hold
    assert from_disposition("Customer Busy") == s.REACHED_NO_DATE
    assert from_disposition("Wants Human") == s.WANTS_HUMAN
    assert from_disposition("") is None and from_disposition("Something new") is None
    # promise spans, as Sarvam reports them
    assert promise_from_text("3 days", T) == date(2026, 10, 5)
    assert promise_from_text("60 days", T) == date(2026, 12, 1)
    assert promise_from_text("two weeks", T) == date(2026, 10, 16)
    assert promise_from_text("within a week", T) == date(2026, 10, 9)
    # explicit dates
    assert promise_from_text("15 October", T) == date(2026, 10, 15)
    assert promise_from_text("October 15th", T) == date(2026, 10, 15)
    assert promise_from_text("2026-10-20", T) == date(2026, 10, 20)
    assert promise_from_text("15/10/2026", T) == date(2026, 10, 15)
    assert promise_from_text("5 January", T) == date(2027, 1, 5)          # passed this year -> next
    assert promise_from_text("1 September", T) is None                    # 11 months away: not real
    assert promise_from_text("tomorrow", T) == date(2026, 10, 3)
    assert promise_from_text("", T) is None
    # fallback reads English transcripts; "kal" inside a name is not "tomorrow"
    assert extract("[agent] Am I speaking to Kalpana Apparels?\n[user] yes", True, T).outcome == s.REACHED_NO_DATE
    assert extract("[user] I have already paid last week", True, T).outcome == s.CLAIMS_PAID
    assert extract("[user] I will pay in five days", True, T).promise_date == date(2026, 10, 7)
    assert extract("", False, T).outcome == s.NO_ANSWER
    print("OK  dispositions, promise dates, transcript fallback")
