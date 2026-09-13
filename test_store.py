"""Self-check for the SQLite store round-trip. Run: python3 test_store.py"""
import os, tempfile
from datetime import date
import store, schedule as s

T = date(2026, 9, 5)
path = os.path.join(tempfile.mkdtemp(), "t.db")
db = store.Store(path)

# fresh: nothing scheduled
assert db.schedule_state() == {}

# a promise pushes the next call to promise_date + 1 and persists
na = db.record_outcome("ACME", "9876543210", s.PROMISED, attempt_no=1, today=T,
                       promise_date=date(2026, 9, 20), transcript="theek hai 20 ko")
assert na.next_date == date(2026, 9, 21)
st = db.schedule_state()["ACME"]
assert st["status"] == s.SCHEDULED and st["next_date"] == date(2026, 9, 21)

# a dispute parks the client for staff (handoff) and survives reopen
db.record_outcome("BObtq", "9811111111", s.DISPUTED, attempt_no=1, today=T)
db.close()
db2 = store.Store(path)
assert db2.schedule_state()["BObtq"]["status"] == s.HANDOFF

# the attempt log recorded both calls
n = db2.db.execute("SELECT COUNT(*) FROM calls").fetchone()[0]
assert n == 2
print("OK  store persists attempts + follow-up state")
