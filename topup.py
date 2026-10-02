"""Record money added to the calling balance, or show the balance.

    python3 topup.py                         # balance and history
    python3 topup.py 5000 "UPI ref 41234"    # add Rs 5,000
    python3 topup.py -250 "entered twice"    # a negative amount corrects a mistake

Run on the machine where the app runs (it writes to aura.db). The dashboard only shows
the balance; it has no way to add money, so the customer can't top themselves up.
"""
from __future__ import annotations
import sys

import db
import parse


def main(argv: list[str]) -> int:
    conn = db.connect()
    if len(argv) > 1:
        try:
            amount = float(argv[1].replace(",", ""))
        except ValueError:
            print(f"Not an amount: {argv[1]!r}. Example: python3 topup.py 5000 \"UPI ref 41234\"")
            return 1
        if amount == 0 or abs(amount) > 10_00_000:
            print("The amount must be non-zero and under Rs 10,00,000.")
            return 1
        db.add_topup(conn, amount, " ".join(argv[2:]))
        print(f"{'Added' if amount > 0 else 'Removed'} {parse.money(abs(amount))}.")

    b = db.balance(conn)
    print(f"\nBalance        {parse.money(b['balance'])}")
    print(f"Added in total {parse.money(b['added'])}")
    print(f"Spent on calls {parse.money(b['spent'])}   (test calls, not charged: {parse.money(b['test_spent'])})")
    history = db.list_topups(conn)[:10]
    if history:
        print("\nLatest top-ups:")
        for t in history:
            print(f"  {t['created_at'][:16].replace('T', ' ')}  {parse.money(t['amount']):>12}  {t['note']}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
