"""Parse a Softcon "Outstanding Payment Details" CSV export. See PARSER_NOTES.md.

Pure functions: no database, no IO beyond reading the file.

Line types, by first cell:
    Agent Name : ...                          -> current salesperson
    "Party Name : NAME   Area - AREA, ph, ..." -> new party (one quoted cell)
    Tp                                        -> column header, repeats per party
    Sa / Op / Cn                              -> document on the current party
    (empty), Outst populated                  -> party subtotal, used to verify our sum
    blank                                     -> skipped

`Due` is days overdue PAST the credit term, left blank while a bill is still
within term. It is not days since the bill date, and blank never means zero.
"""
from __future__ import annotations
import csv
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

import config

DOC_TYPES = {"Sa", "Op", "Cn"}          # sales bill, opening balance, credit note / return
PLACEHOLDER_DATES = {"1/2/00", "01/02/00", "0/0/00", "00/00/00", "1/1/00", "01/01/00"}
# Softcon writes M/D/YY (e.g. 8/20/26). Day-first is only a fallback for values that
# cannot be month-first.
_DATE_FORMATS = ("%m/%d/%y", "%m/%d/%Y", "%d/%m/%y", "%d/%m/%Y", "%Y-%m-%d")
_DEFAULT_COLS = {"tp": 0, "bilno": 1, "bildt": 2, "outst": 3, "due": 4, "comments": 8}


@dataclass
class Phone:
    number: str
    kind: str                           # "mobile" | "landline"


@dataclass
class Document:
    tp: str
    bill_no: str                        # "852"
    fy: str | None                      # "26-27"
    bill_date: date | None
    outst: float                        # credit notes / advances are negative
    days_due: int | None                # days past term; None = still within term
    comments: str = ""

    @property
    def is_overdue(self) -> bool:
        return self.days_due is not None

    @property
    def ref(self) -> str:
        """Speakable reference: "852 of FY 26-27", never "852/26-27"."""
        return f"{self.bill_no} of FY {self.fy}" if self.fy else self.bill_no

    def age_days(self, as_of: date | None) -> int | None:
        """Days since the bill date. Display only, never for aging logic."""
        return (as_of - self.bill_date).days if as_of and self.bill_date else None


@dataclass
class Party:
    name_key: str                       # cross-import identity
    display_name: str
    area: str
    salesperson: str
    phones: list[Phone] = field(default_factory=list)
    documents: list[Document] = field(default_factory=list)
    stated_subtotal: float | None = None

    @property
    def primary_phone(self) -> str | None:
        return pick_primary_phone(self.phones)

    @property
    def document_total(self) -> float:
        return round(sum(d.outst for d in self.documents), 2)


@dataclass
class ParseResult:
    parties: list[Party]
    warnings: list[str]
    salespersons: list[str]
    export_date: date | None


# ------------------------------------------------------------------ normalisation
def normalize_name(raw: str) -> str:
    """Upper-case, collapse whitespace, strip trailing punctuation. The identity key."""
    return " ".join((raw or "").split()).upper().rstrip(" .,;:-")


def normalize_phone(raw: str) -> Phone | None:
    """Strip non-digits and +91 / 91 / 0 prefixes, then classify. None for blanks and 0."""
    digits = re.sub(r"\D", "", raw or "")
    if not digits or set(digits) == {"0"}:
        return None
    if len(digits) == 12 and digits.startswith("91"):
        digits = digits[2:]
    elif len(digits) == 11 and digits.startswith("0"):
        digits = digits[1:]
    kind = "mobile" if len(digits) == 10 and digits[0] in "6789" else "landline"
    return Phone(digits, kind)


def pick_primary_phone(phones: list[Phone]) -> str | None:
    """First mobile, or None. Landlines lack an STD code, so they are never dialled."""
    return next((p.number for p in phones if p.kind == "mobile"), None)


def split_bill_no(raw: str) -> tuple[str, str | None]:
    """"852/26-27" -> ("852", "26-27")."""
    s = (raw or "").strip()
    if "/" not in s:
        return s, None
    no, fy = s.split("/", 1)
    return no.strip(), fy.strip() or None


def parse_date(raw: str) -> date | None:
    """None for blanks and the export's placeholder dates (e.g. 1/2/00)."""
    s = (raw or "").strip()
    if not s or s in PLACEHOLDER_DATES:
        return None
    for fmt in _DATE_FORMATS:
        try:
            d = datetime.strptime(s, fmt).date()
        except ValueError:
            continue
        return d if d.year >= 2005 else None
    return None


def parse_party_header(cell: str) -> tuple[str, str, list[Phone]]:
    """The party line is ONE quoted CSV cell, so its inner commas are ours to split.

    "Party Name : ACME TEXTILES   Area - LOCAL, 9000000000, 0, 0, 0"
        -> ("ACME TEXTILES", "LOCAL", [Phone("9000000000", "mobile")])
    Trailing 0s are empty phone slots, not numbers.
    """
    body = re.sub(r"^\s*Party Name\s*:\s*", "", cell or "")
    parts = re.split(r"\bArea\s*-", body, maxsplit=1)
    name, rest = parts[0], (parts[1] if len(parts) == 2 else "")
    chunks = [c.strip() for c in rest.split(",")]
    area = chunks[0] if chunks else ""
    phones: list[Phone] = []
    for chunk in chunks[1:]:
        p = normalize_phone(chunk)
        if p and all(p.number != q.number for q in phones):
            phones.append(p)
    return " ".join(name.split()), area, phones


# ---------------------------------------------------------------------- main pass
def parse(path: str) -> ParseResult:
    with open(path, newline="", encoding="utf-8-sig", errors="replace") as f:
        return parse_rows(csv.reader(f))


def parse_rows(rows) -> ParseResult:
    parties: list[Party] = []
    by_key: dict[str, Party] = {}
    warnings: list[str] = []
    salespersons: list[str] = []
    salesperson = ""
    cur: Party | None = None
    cols = dict(_DEFAULT_COLS)

    for lineno, row in enumerate(rows, 1):
        cells = [c.strip() for c in row]
        if not any(cells):
            continue
        first = cells[0]

        def cell(name: str) -> str:
            i = cols.get(name)
            return cells[i] if i is not None and i < len(cells) else ""

        if first.startswith("Agent Name"):
            salesperson = " ".join(first.split(":", 1)[1].split()) if ":" in first else ""
            if salesperson and salesperson not in salespersons:
                salespersons.append(salesperson)

        elif first.startswith("Party Name"):
            name, area, phones = parse_party_header(first)
            key = normalize_name(name)
            if not key:
                warnings.append(f"line {lineno}: party line with no name")
                cur = None
            elif key in by_key:
                cur = by_key[key]
                cur.phones += [p for p in phones if all(p.number != q.number for q in cur.phones)]
                warnings.append(f"line {lineno}: {name} appears twice in the file; merged")
            else:
                cur = Party(key, name, area, salesperson, phones)
                by_key[key] = cur
                parties.append(cur)

        elif first == "Tp":
            names = {c.lower(): i for i, c in enumerate(cells) if c}
            cols = {k: names.get(k, v) for k, v in _DEFAULT_COLS.items()}

        elif first in DOC_TYPES:
            if cur is None:
                warnings.append(f"line {lineno}: {first} document before any party")
                continue
            outst = _to_float(cell("outst"))
            if outst is None:
                warnings.append(f"line {lineno}: {cur.display_name}: unreadable Outst {cell('outst')!r}")
                continue
            bill_no, fy = split_bill_no(cell("bilno"))
            cur.documents.append(Document(
                tp=first, bill_no=bill_no, fy=fy, bill_date=parse_date(cell("bildt")),
                outst=outst, days_due=_to_int(cell("due")), comments=cell("comments"),
            ))

        elif first == "" and _to_float(cell("outst")) is not None:
            if cur is None:
                warnings.append(f"line {lineno}: subtotal before any party")
            else:
                cur.stated_subtotal = _to_float(cell("outst"))

        elif first.lower().startswith("outstanding payment"):
            continue                                        # report title

        else:
            warnings.append(f"line {lineno}: unrecognised line starting {first[:40]!r}")

    # subtotal reconciliation: the parser's own proof of correctness
    for p in parties:
        if p.stated_subtotal is None:
            warnings.append(f"{p.display_name}: no subtotal row to reconcile against")
        elif abs(p.document_total - p.stated_subtotal) > config.SUBTOTAL_TOLERANCE:
            warnings.append(f"{p.display_name}: documents sum to {p.document_total:,.2f} "
                            f"but the file's subtotal is {p.stated_subtotal:,.2f}")

    export_date = derive_export_date(parties)
    if export_date is None:
        warnings.append("could not derive the export date (no overdue line has a bill date)")
    return ParseResult(parties, warnings, salespersons, export_date)


def derive_export_date(parties: list[Party]) -> date | None:
    """The file has no run date. bill_date + days_due is at most the run date; take the max.

    Exact whenever any party has a zero-day credit term, which this supplier does.
    """
    cands = [d.bill_date + timedelta(days=d.days_due)
             for p in parties for d in p.documents
             if d.bill_date and d.days_due is not None]
    return max(cands) if cands else None


# ------------------------------------------------------------------------ helpers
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


def money(v: float | None) -> str:
    """Rupees with Indian grouping, paise only when needed: 4986.5 -> ₹4,986.50, 9 -> ₹9."""
    v = round(v or 0, 2)
    whole, paise = divmod(round(abs(v) * 100), 100)
    return ("−" if v < 0 else "") + "₹" + inr(whole) + (f".{paise:02d}" if paise else "")


def _to_float(s: str) -> float | None:
    try:
        return float((s or "").replace(",", ""))
    except ValueError:
        return None


def _to_int(s: str) -> int | None:
    f = _to_float(s)
    return None if f is None else int(f)
