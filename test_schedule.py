"""Self-check for the follow-up rules + call-list builder. Run: python3 test_schedule.py"""
from datetime import date, timedelta
import schedule as s
import parse

T = date(2026, 9, 5)

# --- next_action rules ---
assert s.next_action(s.PROMISED, T, date(2026, 9, 20)).next_date == date(2026, 9, 21)
assert s.next_action(s.PROMISED, T, None).next_date == T + timedelta(days=7)  # promise w/o date
assert s.next_action(s.REACHED_NO_DATE, T).next_date == T + timedelta(days=7)
assert s.next_action(s.NO_ANSWER, T, attempt_no=1).next_date == T + timedelta(days=1)
assert s.next_action(s.NO_ANSWER, T, attempt_no=3).status == s.HANDOFF   # gave up -> staff
assert s.next_action(s.DISPUTED, T).status == s.HANDOFF
assert s.next_action(s.WANTS_HUMAN, T).flag == s.WANTS_HUMAN
assert s.next_action(s.CLAIMS_PAID, T).status == s.DONE
assert s.DISPUTED in s.ALERT_FLAGS and s.WANTS_HUMAN in s.ALERT_FLAGS

# --- build_call_list against real callable clients ---
callable_, _ = parse.split_callable(parse.parse("sample_outstanding.csv"))

# no prior state -> everyone owing with a mobile is due today
assert len(s.build_call_list(callable_, {}, T)) == len(callable_)

# a client promised for the 20th must NOT be called before the 21st
name = callable_[0].name
promised = {name: {"status": s.SCHEDULED, "next_date": date(2026, 9, 21), "attempt_no": 1}}
due_names = {d.name for d in s.build_call_list(callable_, promised, T)}
assert name not in due_names
# ...but is due once we reach the 21st, and attempt_no increments
due_21 = s.build_call_list(callable_, promised, date(2026, 9, 21))
hit = next(d for d in due_21 if d.name == name)
assert hit.attempt_no == 2

# handoff / done clients are never auto-called again
parked = {name: {"status": s.HANDOFF, "next_date": None, "attempt_no": 3}}
assert name not in {d.name for d in s.build_call_list(callable_, parked, T)}

print("OK  rules + call-list builder behave")
