"""Make ONE controlled test call. Never dials a client unless you say so.

    python3 dial.py +919999999999                  # dry run: print the exact payload
    python3 dial.py +919999999999 --live           # actually place the call
    python3 dial.py +919999999999 --live --client "DIVINE"

Uses a real client's figures (so the agent says real amounts) but dials the
number YOU give. Defaults to dry-run because a live call costs money and rings
a real phone.
"""
from __future__ import annotations
import argparse
import json
import os
import sys
import uuid
from datetime import date

from dotenv import load_dotenv

import agent
import orchestrate
import voice
from store import Store

load_dotenv()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("number", help="number to dial, e.g. +919999999999 (YOUR phone)")
    ap.add_argument("--client", help="use this client's real figures (default: first due)")
    ap.add_argument("--live", action="store_true", help="actually place the call")
    ap.add_argument("--csv", default="sample_outstanding.csv")
    ap.add_argument("--db", default="followup.db")
    args = ap.parse_args()

    store = Store(args.db)
    due = orchestrate.due_today(args.csv, store, date.today())
    if not due:
        print("no clients due — nothing to model the call on")
        return 1
    pick = due[0]
    if args.client:
        matches = [d for d in due if args.client.upper() in d.name.upper()]
        if not matches:
            print(f"no due client matching {args.client!r}")
            return 1
        pick = matches[0]

    rendered = agent.render(agent.context_from_due(pick))
    # correlation id travels in webhook metadata only (Sarvam echoes it back)
    call_ref = uuid.uuid4().hex[:12]
    req = voice.CallRequest(
        to_number=orchestrate._e164(args.number),
        variables=rendered["variables"],
        first_message=rendered["first_message"],
        webhook_url=os.getenv("SARVAM_WEBHOOK_URL", ""),
        metadata={"client_name": pick.name, "attempt_no": pick.attempt_no,
                  "call_ref": call_ref, "test": True},
    )

    print(f"modelling on client : {pick.name}  (Rs {rendered['variables']['outstanding_amount']}, "
          f"{pick.bill_count} bills, {pick.oldest_due_days} days, tone={pick.tone_tier})")
    print(f"dialling            : {req.to_number}")
    print(f"greeting            : {rendered['first_message']}")

    try:
        cfg = voice.SarvamConfig.from_env()
    except RuntimeError as e:
        print(f"\n!! {e}\n   Fill .env (see .env.example) before a live call.")
        return 1

    provider = voice.SarvamProvider(cfg)
    print("\n--- payload ---")
    print(json.dumps(provider.payload(req), indent=2, ensure_ascii=False))

    if not args.live:
        print("\nDRY RUN — nothing dialled. Re-run with --live to place the call.")
        return 0
    if not req.webhook_url:
        print("\n!! SARVAM_WEBHOOK_URL is empty — you'd get no transcript back. Aborting.")
        return 1

    attempt_id = provider.start_call(req)
    store.mark_dispatched(attempt_id, pick.name, args.number, pick.attempt_no, date.today(),
                          call_ref=call_ref)
    print(f"\nCALL PLACED. attempt_id={attempt_id}")
    print("Watch the webhook server log; then: curl localhost:8080/webhooks/latest")
    return 0


if __name__ == "__main__":
    sys.exit(main())
