"""Regression guard from PARSER_NOTES.md §7, run against the reference export.

If a refactor moves any of these numbers, the parser is wrong — the file has not changed.

    python3 check_parser.py [path/to/reference.csv]
"""
from __future__ import annotations
import sys
from collections import Counter
from datetime import date

import config
import parse
import snapshot


def main(path: str) -> int:
    r = parse.parse(path)
    docs = [d for p in r.parties for d in p.documents]
    snaps = snapshot.build_all(r)
    s = list(snaps.values())

    checks = [
        ("parties", len(r.parties), 78),
        ("documents", len(docs), 464),
        ("total_outstanding", round(sum(d.outst for d in docs), 2), 4606920.0),
        ("overdue_amount", round(sum(d.outst for d in docs if d.outst > 0 and d.is_overdue), 2), 2558252.0),
        ("export_date", r.export_date, date(2026, 9, 2)),
        ("blank Due lines", sum(1 for d in docs if d.days_due is None), 230),
        ("parse warnings", len(r.warnings), 0),
        ("subtotals reconciled", sum(1 for p in r.parties if p.stated_subtotal is not None
                                     and abs(p.document_total - p.stated_subtotal) <= config.SUBTOTAL_TOLERANCE), 78),
        ("credit notes negative", (sum(1 for d in docs if d.tp == "Cn" and d.outst < 0),
                                   sum(1 for d in docs if d.tp == "Cn")), (36, 36)),
        ("parties with no phone", sum(1 for p in r.parties if not p.phones), 15),
        ("landline-only parties", sum(1 for p in r.parties if p.phones and p.primary_phone is None), 3),
        ("mobile + landline parties", sum(1 for p in r.parties
                                          if {x.kind for x in p.phones} == {"mobile", "landline"}), 3),
        ("landline promoted to primary", sum(1 for p in r.parties for x in p.phones
                                             if x.kind == "landline" and x.number == p.primary_phone), 0),
        ("bucket counts", dict(Counter(x.bucket for x in s)),
         {"current": 33, "1_30": 6, "31_90": 13, "91_365": 7, "365_plus": 19}),
        ("callable parties", sum(1 for x in s if x.callable), 29),
        # invariants on the amount the agent is allowed to ask for
        ("collectable <= overdue and <= net", sum(1 for x in s if x.collectable_amount > x.overdue_amount + 0.01
                                                  or x.collectable_amount > max(x.net_outstanding, 0) + 0.01), 0),
        ("callable but outside amount limits", sum(1 for x in s if x.callable and not
                                                   config.MIN_COLLECTABLE <= x.collectable_amount <= config.HIGH_VALUE_THRESHOLD), 0),
        ("callable but nothing overdue", sum(1 for x in s if x.callable and x.overdue_amount <= 0), 0),
    ]

    failed = 0
    for name, got, want in checks:
        ok = got == want
        failed += not ok
        print(f"{'ok  ' if ok else 'FAIL'}  {name:<36} {got}" + ("" if ok else f"   (expected {want})"))
    for w in r.warnings[:10]:
        print("      warning:", w)

    reasons = Counter(reason for x in s for reason in x.exclusion_reasons)
    print(f"\nexclusion reasons (a party can have several): {dict(reasons)}")
    print("PASS" if not failed else f"{failed} CHECK(S) FAILED")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else "sample_outstanding.csv"))
