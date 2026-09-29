"""Debugging CLI: place ONE party's call to a number YOU choose, through the same code path
as the dashboard. It is recorded as a test-mode call, so it never creates real promises or
holds, and never counts against the party's cooldown or attempt cap.

    python3 dial.py --list                                  # parties in the current exports
    python3 dial.py "PARTY NAME" --to +919999999999             # dry run: variables, payload, webhook check
    python3 dial.py "PARTY NAME" --to +919999999999 --live      # dials --to

Real customer calls go through the dashboard, never this script.
"""
from __future__ import annotations
import argparse
import json
import os
import sys
from datetime import datetime

from dotenv import load_dotenv

import agent
import db
import orchestrate
import parse
import schedule
import voice

load_dotenv()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("party", nargs="?", help="party name, or part of it")
    ap.add_argument("--to", help="number to dial (your own)")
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

    rendered = agent.render(orchestrate.call_context(conn, row, test_mode=True, now=now))
    print(f"party      : {row['display_name']}  (collectable Rs {parse.inr(row['collectable_amount'] or 0)},"
          f" {row['overdue_bill_count']} overdue bills, oldest {row['oldest_days']} days, tone {row['tone']})")
    if row["reasons"]:
        print(f"note       : the dashboard would not call this party: "
              f"{', '.join(schedule.label(x) for x in row['reasons'])}")
    print(f"dialling   : {orchestrate.e164(args.to)}  (test mode)")
    print(f"greeting   : {rendered['first_message']}")
    print(f"history    : {rendered['variables']['call_history']}")

    webhook_url = os.getenv("SARVAM_WEBHOOK_URL", "")
    problem = orchestrate.webhook_problem(webhook_url)
    print(f"webhook    : {'OK  ' + webhook_url if problem is None else '!! ' + problem}")

    try:
        provider = voice.SarvamProvider(voice.SarvamConfig.from_env())
    except RuntimeError as e:
        print(f"\n!! {e}\n   Fill .env (see .env.example) before a live call.")
        return 1
    preview = voice.CallRequest(to_number=orchestrate.e164(args.to), variables=rendered["variables"],
                                first_message=rendered["first_message"], webhook_url=webhook_url,
                                metadata={"call_ref": "(generated when dialling)", "test": True})
    print("\n--- payload ---")
    print(json.dumps(provider.payload(preview), indent=2, ensure_ascii=False))

    if not args.live:
        print("\nDRY RUN - nothing dialled. Add --live to place the call.")
        return 0
    if problem:
        print("\nAborting: the call would connect, but the result would never reach the app.")
        return 1

    batch_id = db.create_batch(conn, [row["party_id"]], test_number=args.to, now=now, validate=False)
    attempt = db.next_queued(conn, batch_id)
    attempt_id = orchestrate.dispatch(conn, attempt, provider, test_number=args.to)
    db.finish_batch(conn, batch_id, "done")
    print(f"\nCALL PLACED. attempt_id={attempt_id}. The result appears on the party page when the call ends.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
