"""Self-check for transcript -> outcome extraction. Run: python3 test_extract.py"""
from datetime import date
import extract
import schedule as s

T = date(2026, 9, 13)

def oc(text, answered=True):
    return extract.extract(text, answered, T)

assert oc("", answered=False).outcome == s.NO_ANSWER
assert oc("yeh galat number hai").outcome == s.WRONG_NUMBER
assert oc("woh toh maine payment kar diya tha").outcome == s.CLAIMS_PAID
assert oc("aap owner se baat karo").outcome == s.WANTS_HUMAN
assert oc("itna amount nahi banta, hisaab galat hai").outcome == s.DISPUTED
assert oc("koi fixed date nahi de sakta abhi").outcome == s.REACHED_NO_DATE

# date parsing — relative spans are the MAIN path (agent asks "kitne din mein?")
assert oc("3 din me de dunga").promise_date == date(2026, 9, 16)
assert oc("paanch din mein kar dunga").promise_date == date(2026, 9, 18)   # Hindi numeral
assert oc("panch din").promise_date == date(2026, 9, 18)                   # spelling variant
assert oc("do hafte lagenge").promise_date == date(2026, 9, 27)            # 2 weeks
assert oc("ek mahine mein").promise_date == date(2026, 10, 13)             # a month
assert oc("hafte mein kar dunga").promise_date == date(2026, 9, 20)        # bare unit = 1 week
assert oc("das pandrah din").promise_date == date(2026, 9, 28)             # range -> later end
assert oc("kal kar dunga").promise_date == date(2026, 9, 14)
assert oc("parso").promise_date == date(2026, 9, 15)
assert oc("agle hafte").promise_date == date(2026, 9, 20)

# calendar dates still work as fallback (client volunteers one)
r = oc("main 20 tareekh tak payment kar dunga")
assert r.outcome == s.PROMISED and r.promise_date == date(2026, 9, 20)
# a day already past this month rolls to next month
assert oc("5 tareekh ko").promise_date == date(2026, 10, 5)

# absurd spans are not treated as a promise
assert oc("do saal baad dekhenge").outcome == s.REACHED_NO_DATE

print("OK  extraction covers every branch")
