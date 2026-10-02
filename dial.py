"""Debugging CLI: place ONE party's call to a number YOU choose, through the same code path
as the dashboard (the relay). It is recorded as a test-mode call, so it is never charged,
never creates real promises or holds, and never counts against the party's cooldown or
attempt cap. The relay only accepts test calls to numbers in its TEST_NUMBERS list.

    python3 dial.py --list                                  # parties in the current exports
    python3 dial.py "PARTY NAME" --to +919999999999         # dry run: variables + relay check
    python3 dial.py "PARTY NAME" --to +919999999999 --live  # dials --to

The result is collected by the running app (app.py) and appears on the party page.
Real customer calls go through the dashboard, never this script.
"""
from __future__ import annotations
import argparse
import json
import sys
from datetime import datetime

import config
import db
import orchestrate
import parse
import relay_client
import schedule


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("party", nargs="?", help="party name, or part of it")
    ap.add_argument("--to", help="number to dial (your own, registered on the relay)")
    ap.add_argument("--live", action="store_true", help="actually place the call")
    ap.add_argument("--list", action="store_true", help="list parties in the current exports")
    args = ap.parse_args()

    conn = db.connect()
    now = datetime.now()
    rows = db.queue(conn, now)
    if not rows:
        print("No imported data yet. Upload an export in the dashboard first.")
        return 1

    if args.list or not args.party:
        for r in rows:
            status = "callable" if r["callable"] else ", ".join(schedule.label(x) for x in r["reasons"])
            print(f"{r['display_name'][:34]:<34} Rs {parse.inr(r['collectable_amount'] or 0):>9}  "
                  f"{r['bucket']:<9} {status}")
        return 0

    wanted = parse.normalize_name(args.party)
    matches = [r for r in rows if r["name_key"] == wanted] or [r for r in rows if wanted in r["name_key"]]
    if len(matches) != 1:
        print(f"{'No' if not matches else len(matches)} parties match {args.party!r}"
              + (": " + ", ".join(r["display_name"] for r in matches) if matches else ""))
        return 1
    row = matches[0]
    if not args.to:
        print("--to is required: dial.py only ever calls a number you choose.")
        return 1
    to = orchestrate.e164(args.to)

    variables = orchestrate.call_variables(conn, row, test_mode=True, now=now)
    print(f"party      : {row['display_name']}")
    if row["reasons"]:
        print(f"note       : the dashboard would not call this party: "
              f"{', '.join(schedule.label(x) for x in row['reasons'])}")
    print(f"dialling   : {to}  (test mode, not charged)")
    problem = relay_client.problem(to)
    print(f"relay      : {'OK  ' + config.RELAY_URL if problem is None else '!! ' + problem}")
    print("\n--- variables sent to the agent ---")
    print(json.dumps(variables, indent=2, ensure_ascii=False))

    if not args.live:
        print("\nDRY RUN - nothing dialled. Add --live to place the call.")
        return 0
    if problem:
        print("\nAborting: fix the relay problem above first.")
        return 1

    batch_id = db.create_batch(conn, [row["party_id"]], test_number=to, now=now, validate=False)
    attempt = db.next_queued(conn, batch_id)
    attempt_id = orchestrate.dispatch(conn, attempt, relay_client.RelayProvider(), test_number=to)
    db.finish_batch(conn, batch_id, "done")
    print(f"\nCALL PLACED. attempt_id={attempt_id}. The running app collects the result; "
          "it appears on the party page when the call ends.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
