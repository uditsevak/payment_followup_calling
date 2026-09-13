"""Parse a Softcon "Outstanding Payment Details" CSV export into per-client dues.

The export is a grouped report, not a flat table:
    Agent Name : ...
    "Party Name : NAME   Area - LOCAL, <phone>, <phone2>, 0, 0"
    Tp,BilNo,BilDt,Outst,Due,...          <- header, repeats per client
    Sa,852/26-27,8/1/26,18534,32,...      <- one open document
    ...
    ,,,57692,,...                          <- party subtotal (blank Tp)

This file is the whole data source. Because it's an *outstanding* report, a
settled client simply vanishes from the next export, so we never track "paid" —
the newest file is the source of truth for who still owes.
"""
from __future__ import annotations
import csv
import re
from dataclasses import dataclass, field

# columns of a detail row: Tp,BilNo,BilDt,Outst,Due,Dis,LRNo,LRDt,Comments,...
DOC_TYPES = {"Sa", "Op", "Cn"}  # sales bill, opening balance, credit note/return
_PARTY_RE = re.compile(r"Party Name\s*:\s*(.*?)\s+Area\s*-\s*(.*)$")


@dataclass
class Bill:
    tp: str
    no: str
    date: str
    outst: float
    due_days: int | None


@dataclass
class Client:
    name: str
    agent: str
    phones: list[str] = field(default_factory=list)
    bills: list[Bill] = field(default_factory=list)

    @property
    def total_outst(self) -> float:
        return round(sum(b.outst for b in self.bills), 2)

    @property
    def bill_count(self) -> int:
        return len(self.bills)

    @property
    def oldest_due_days(self) -> int | None:
        vals = [b.due_days for b in self.bills if b.due_days is not None]
        return max(vals) if vals else None

    @property
    def mobiles(self) -> list[str]:
        return [p for p in self.phones if is_mobile(p)]

    @property
    def callable(self) -> bool:
        return bool(self.mobiles) and self.total_outst > 0

    @property
    def tone_tier(self) -> str:
        """gentle < 90 days, firm 90-365, firmer > 365 (by most-overdue bill)."""
        d = self.oldest_due_days or 0
        return "gentle" if d <= 90 else "firm" if d <= 365 else "firmer"


def inr(n: float) -> str:
    """Indian-grouped rupees, e.g. 4606920 -> '46,06,920'."""
    n = int(round(n)); sign = "-" if n < 0 else ""; s = str(abs(n))
    if len(s) <= 3:
        return sign + s
    head, tail = s[:-3], s[-3:]
    parts = []
    while len(head) > 2:
        parts.insert(0, head[-2:]); head = head[:-2]
    parts.insert(0, head)
    return sign + ",".join(parts) + "," + tail


def is_mobile(num: str) -> bool:
    """Indian mobile = 10 digits starting 6-9. Landlines/malformed are not."""
    return len(num) == 10 and num[0] in "6789"


def normalize_name(name: str) -> str:
    return " ".join(name.split()).upper()


def _phones_from_area(area: str) -> list[str]:
    # "LOCAL, 9000000000, 25245877, 0, 0" -> ["9000000000", "25245877"]
    return [t.strip() for t in area.split(",") if t.strip().isdigit() and t.strip() != "0"]


def parse(path: str) -> list[Client]:
    clients: list[Client] = []
    agent = ""
    cur: Client | None = None
    with open(path, newline="") as f:
        for row in csv.reader(f):
            if not row:
                continue
            c0 = row[0].strip()
            if c0.startswith("Agent Name"):
                agent = c0.split(":", 1)[1].strip()
            elif c0.startswith("Party Name"):
                m = _PARTY_RE.search(c0)
                name = normalize_name(m.group(1)) if m else normalize_name(c0)
                phones = _phones_from_area(m.group(2)) if m else []
                cur = Client(name=name, agent=agent, phones=phones)
                clients.append(cur)
            elif c0 in DOC_TYPES and cur is not None:
                cur.bills.append(Bill(
                    tp=c0,
                    no=row[1].strip(),
                    date=row[2].strip(),
                    outst=_num(row[3]),
                    due_days=_int(row[4]),
                ))
            # header rows ("Tp"), subtotal rows (blank Tp), title -> ignored
    return clients


def split_callable(clients: list[Client]) -> tuple[list[Client], list[Client]]:
    """(callable via mobile, manual-follow-up: no/landline-only/malformed phone)."""
    callable_ = [c for c in clients if c.callable]
    manual = [c for c in clients if not c.callable and c.total_outst > 0]
    return callable_, manual


def _num(s: str) -> float:
    try:
        return float(s.strip())
    except (ValueError, AttributeError):
        return 0.0


def _int(s: str) -> int | None:
    try:
        return int(s.strip())
    except (ValueError, AttributeError):
        return None


if __name__ == "__main__":
    import sys
    clients = parse(sys.argv[1] if len(sys.argv) > 1 else "sample_outstanding.csv")
    callable_, manual = split_callable(clients)
    total = round(sum(c.total_outst for c in clients))
    print(f"clients={len(clients)}  total_outstanding=Rs {total:,}")
    print(f"callable(mobile)={len(callable_)}  manual-follow-up={len(manual)}")
    print("\nmanual follow-up (no usable mobile):")
    for c in manual:
        print(f"  {c.name:<38} phones={c.phones or '[]'}  Rs {round(c.total_outst):>8,}")
