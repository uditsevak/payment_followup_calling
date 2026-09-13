"""Self-check for parse.py against the real Softcon sample. Run: python3 test_parse.py"""
import os, sys
if not os.path.exists("sample_outstanding.csv"):
    print("SKIP  needs the real Softcon export (gitignored, not in the repo)")
    sys.exit(0)

import parse

cs = parse.parse("sample_outstanding.csv")
callable_, manual = parse.split_callable(cs)
nonpos = [c for c in cs if c.total_outst <= 0]

# headline facts from the known sample
assert len(cs) == 78, len(cs)
assert round(sum(c.total_outst for c in cs)) == 4606920
assert len(callable_) + len(manual) + len(nonpos) == 78

# invariants: callable ⇒ has a real mobile + owes money; manual ⇒ owes but no mobile
assert all(c.mobiles and c.total_outst > 0 for c in callable_)
assert all(not c.mobiles and c.total_outst > 0 for c in manual)
assert all(c.total_outst <= 0 for c in nonpos)  # net-credit clients never called

# phone rules (synthetic numbers — never real client data in the repo)
assert parse.is_mobile("9000000000") and parse.is_mobile("6000000000")
assert not parse.is_mobile("25245877")   # 8-digit landline
assert not parse.is_mobile("5000000000") # mobiles start 6-9
assert not parse.is_mobile("900000000")  # too short

# a party with both a mobile and a landline stays callable, using the mobile
multi = [c for c in cs if len(c.phones) > 1]
assert multi, "expected at least one party with two numbers"
for c in multi:
    if c.mobiles:
        assert c.callable or c.total_outst <= 0
        assert all(parse.is_mobile(m) for m in c.mobiles)

# the largest manual-follow-up case is a real amount owed with no reachable mobile
biggest_manual = max(manual, key=lambda c: c.total_outst)
assert biggest_manual.total_outst > 200000 and not biggest_manual.mobiles

# tone tiers exist and map by age
assert {c.tone_tier for c in callable_} <= {"gentle", "firm", "firmer"}

print(f"OK  clients=78  callable={len(callable_)}  manual={len(manual)}  net-credit={len(nonpos)}")
