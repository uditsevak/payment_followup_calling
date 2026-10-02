"""Every business threshold in one place.

Each value can be overridden by an environment variable of the same name (in `.env`
or the shell), so they can be changed without reading Python.
"""
from __future__ import annotations
import os

from dotenv import load_dotenv

load_dotenv()


def _get(name: str, default, cast=float):
    raw = os.getenv(name)
    return default if raw is None or raw.strip() == "" else cast(raw)


# ---- parsing ----
SUBTOTAL_TOLERANCE = _get("SUBTOTAL_TOLERANCE", 1.0)        # rupees; larger mismatch -> warning

# ---- aging buckets, by days OVERDUE (past the credit term), never by bill age ----
# (name, max days overdue inclusive, tone). "current" = nothing past term: never called.
BUCKETS = (
    ("current", 0, "none"),
    ("1_30", 30, "reminder"),
    ("31_90", 90, "firm"),
    ("91_365", 365, "escalated"),
    ("365_plus", 10**9, "final"),
)

# ---- priority = collectable_amount x age_weight ----
AGE_WEIGHT_CAP_DAYS = _get("AGE_WEIGHT_CAP_DAYS", 500, int)
STALE_DEBT_DAYS = _get("STALE_DEBT_DAYS", 730, int)         # past this, recovery odds collapse
STALE_DEBT_FACTOR = _get("STALE_DEBT_FACTOR", 0.75)

# ---- snapshot-time exclusions ----
MIN_COLLECTABLE = _get("MIN_COLLECTABLE", 2000.0)           # below: the call costs more than the debt
HIGH_VALUE_THRESHOLD = _get("HIGH_VALUE_THRESHOLD", 100000.0)  # above: the owner calls personally

# ---- query-time exclusions ----
COOLDOWN_DAYS = _get("COOLDOWN_DAYS", 3, int)               # after any attempt
NO_DATE_CALLBACK_DAYS = _get("NO_DATE_CALLBACK_DAYS", 7, int)  # talked, no date given
PROMISE_BUFFER_DAYS = _get("PROMISE_BUFFER_DAYS", 1, int)   # call the day after a promised date
ATTEMPT_CAP = _get("ATTEMPT_CAP", 3, int)                   # attempts allowed ...
ATTEMPT_WINDOW_DAYS = _get("ATTEMPT_WINDOW_DAYS", 14, int)  # ... within this rolling window

# ---- calling ----
CALL_START_HOUR = _get("CALL_START_HOUR", 9, int)           # local time, inclusive
CALL_END_HOUR = _get("CALL_END_HOUR", 21, int)              # local time, exclusive
MAX_BATCH_SIZE = _get("MAX_BATCH_SIZE", 30, int)
MAX_CONCURRENT_CALLS = _get("MAX_CONCURRENT_CALLS", 2, int)
NO_RESULT_TIMEOUT_MINUTES = _get("NO_RESULT_TIMEOUT_MINUTES", 15, int)
HISTORY_WINDOW_DAYS = _get("HISTORY_WINDOW_DAYS", 90, int)   # earlier calls the agent is told about
COST_PER_MINUTE = _get("COST_PER_MINUTE", 4.5)             # rupees per STARTED minute (67s = 2 min)
EST_MINUTES_PER_CALL = _get("EST_MINUTES_PER_CALL", 2, int)  # for the batch cost estimate only
LOW_BALANCE = _get("LOW_BALANCE", 500.0)                    # the balance shows red below this

# When set, every call is dialled to this number instead of the party's phone.
TEST_DIAL_NUMBER = os.getenv("TEST_DIAL_NUMBER", "").strip()
