"""Transcript -> structured outcome. Provider-independent by design.

A heuristic pass handles the clear cases and keeps the pipeline runnable/testable
with zero external calls. Production should route ambiguous/real transcripts
through an LLM (Claude or Sarvam-M) for robust Hindi understanding — that's a
drop-in `llm_extract` behind the same signature.
ponytail: heuristic is a placeholder for messy real speech; upgrade path is one LLM call.
"""
from __future__ import annotations
import re
from dataclasses import dataclass
from datetime import date, timedelta

import schedule as s

# Hindi/Hinglish cue words per outcome (lowercased match)
_PAID = ("payment kar diya", "kar diya tha", "ho gaya hai", "paid kar")
_DISPUTE = ("galat", "itna amount nahi", "hisaab galat", "nahi banta")
_HUMAN = ("owner se baat", "manager se", "kisi se baat", "baat karao", "unse baat")
_WRONG = ("galat number", "aisa koi shop", "wrong number")


@dataclass
class Outcome:
    outcome: str
    promise_date: date | None = None
    note: str = ""


# Sarvam's agent reports its own disposition string. Match loosely (case/spacing
# vary) and fall through to transcript extraction for anything unrecognised.
_DISPOSITIONS = (
    ("promise", s.PROMISED),
    ("already paid", s.CLAIMS_PAID), ("claims paid", s.CLAIMS_PAID), ("paid", s.CLAIMS_PAID),
    ("dispute", s.DISPUTED),
    ("wrong number", s.WRONG_NUMBER), ("wrong person", s.WRONG_NUMBER),
    ("refus", s.REFUSED), ("hostile", s.REFUSED),
    ("callback", s.WANTS_HUMAN), ("call back", s.WANTS_HUMAN), ("human", s.WANTS_HUMAN),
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


# Hindi numerals as speech-to-text tends to romanize them (several spellings each).
WORD_NUM = {
    "ek": 1, "do": 2, "teen": 3, "tin": 3, "char": 4, "chaar": 4,
    "paanch": 5, "panch": 5, "pach": 5, "chhe": 6, "che": 6, "chah": 6,
    "saat": 7, "sat": 7, "aath": 8, "ath": 8, "nau": 9, "no": 9,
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

    We ask clients for a NUMBER OF DAYS (see agent.py) because Sarvam's speech
    recognition is weak on calendar dates — so relative spans are the main path
    and "N tareekh" is only the fallback for when they volunteer one anyway.
    """
    span = _span_days(t)
    if span is not None:
        return today + timedelta(days=span)
    if "parso" in t:
        return today + timedelta(days=2)
    if "kal" in t:                      # future context: tomorrow
        return today + timedelta(days=1)
    if "aaj" in t:
        return today
    m = re.search(r"(\d{1,2})\s*(tareekh|tarikh|tarik)", t)  # "20 tareekh"
    if m:
        return _day_of_month(int(m.group(1)), today)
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


# ---- production seam (not called by tests / not wired until we pick an LLM) ----
def llm_extract(transcript: str, answered: bool, today: date) -> Outcome:  # pragma: no cover
    """Robust extraction via an LLM. Prompt it to return the same fields as `extract`."""
    raise NotImplementedError("Wire an LLM (Claude/Sarvam-M) with the Outcome schema.")
