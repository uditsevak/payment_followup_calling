"""Self-check for dashboard money formatting + summary math. Run: python3 test_app.py"""
import os, sys
if not os.path.exists("sample_outstanding.csv"):
    print("SKIP  needs the real Softcon export (gitignored, not in the repo)")
    sys.exit(0)

import app, parse

# Indian digit grouping (the fiddly bit)
assert app.inr(4606920) == "46,06,920"
assert app.inr(210708) == "2,10,708"
assert app.inr(999) == "999"
assert app.inr(-58252) == "-58,252"

s = app.summarize(parse.parse("sample_outstanding.csv"))
assert s["n_clients"] == 78 and s["n_owing"] == 72
assert s["n_callable"] == 56 and s["n_manual"] == 16 and s["n_nonpos"] == 6
# owing total excludes net-credit clients, so it's above the raw 46,06,920
assert round(s["total"]) == 4724223
# aging buckets + unknown-age partition the owing set
assert sum(a["clients"] for a in s["aging"]) + s["unknown_age"] == s["n_owing"]
print("OK  dashboard math + ₹ formatting")
