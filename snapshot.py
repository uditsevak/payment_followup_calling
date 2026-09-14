"""Per-party rollup, computed once per import. See PARSER_NOTES.md §4.

Everything downstream (queue, calls, dashboard) reads a Snapshot; nothing else
recomputes aging.
"""
from __future__ import annotations
from dataclasses import dataclass, field

import config
from parse import Party, ParseResult

# Staff flags override everything (set in the dashboard, persisted on the party).
STAFF_FLAGS = ("do_not_call", "manual_hold", "disputed")


@dataclass
class Snapshot:
    name_key: str
    net_outstanding: float          # all documents, credit notes as negatives
    gross_outstanding: float        # positive documents only
    overdue_amount: float           # positive documents past term
    not_yet_due_amount: float       # positive documents still within term
    collectable_amount: float       # what the agent may ask for: min(overdue, net), never < 0
    oldest_days: int | None         # max days overdue across positive documents -> bucket
    newest_days: int | None
    weighted_avg_days: float | None  # rupee-weighted days overdue -> priority
    open_bill_count: int
    overdue_bill_count: int
    has_credit_notes: bool
    credit_note_value: float        # rupees of returns, as a positive number
    max_single_bill: float
    oldest_bill_ref: str | None     # e.g. "1381 of FY 24-25"
    bucket: str
    tone: str
    age_weight: float
    priority_score: float
    exclusion_reasons: list[str] = field(default_factory=list)

    @property
    def callable(self) -> bool:
        return not self.exclusion_reasons

    @property
    def owes_customer(self) -> bool:
        """Unapplied advances / unmatched returns: the business owes this party money."""
        return self.net_outstanding < 0


def bucket_for(days_overdue: int | None) -> tuple[str, str]:
    """(bucket, tone) by days OVERDUE. None or 0 -> current, never called."""
    if not days_overdue:
        name, _, tone = config.BUCKETS[0]
        return name, tone
    for name, max_days, tone in config.BUCKETS[1:]:
        if days_overdue <= max_days:
            return name, tone
    name, _, tone = config.BUCKETS[-1]
    return name, tone


def age_weight(days: float | None) -> float:
    """min(days, 500) / 500, tapered by 0.75 past two years: very old debt rarely recovers."""
    if not days:
        return 0.0
    w = min(days, config.AGE_WEIGHT_CAP_DAYS) / config.AGE_WEIGHT_CAP_DAYS
    if days > config.STALE_DEBT_DAYS:
        w *= config.STALE_DEBT_FACTOR
    return round(w, 4)


def build(party: Party, staff_flags: set[str] | frozenset = frozenset()) -> Snapshot:
    docs = party.documents
    positive = [d for d in docs if d.outst > 0]
    overdue = [d for d in positive if d.is_overdue]
    credit_notes = [d for d in docs if d.tp == "Cn"]

    net = round(sum(d.outst for d in docs), 2)
    overdue_amount = round(sum(d.outst for d in overdue), 2)
    # neither obvious number: overdue alone ignores returns that net it down (a real party
    # nets to Rs 259), net alone includes money still within term
    collectable = round(max(0.0, min(overdue_amount, net)), 2)

    days = [d.days_due for d in overdue]
    weighted = (round(sum(d.outst * d.days_due for d in overdue) / overdue_amount, 1)
                if overdue_amount > 0 else None)
    oldest_doc = max(overdue, key=lambda d: d.days_due, default=None)
    bucket, tone = bucket_for(max(days, default=None))
    weight = age_weight(weighted)

    reasons: list[str] = []
    if not party.phones:
        reasons.append("no_phone")
    elif party.primary_phone is None:
        reasons.append("landline_only")
    if overdue_amount <= 0:
        reasons.append("not_yet_due")
    if net < 0:
        reasons.append("owes_customer")
    if overdue_amount > 0 and net >= 0:
        if collectable < config.MIN_COLLECTABLE:
            reasons.append("below_threshold")
        elif collectable > config.HIGH_VALUE_THRESHOLD:
            reasons.append("high_value")
    reasons += [f for f in STAFF_FLAGS if f in staff_flags]

    return Snapshot(
        name_key=party.name_key,
        net_outstanding=net,
        gross_outstanding=round(sum(d.outst for d in positive), 2),
        overdue_amount=overdue_amount,
        not_yet_due_amount=round(sum(d.outst for d in positive if not d.is_overdue), 2),
        collectable_amount=collectable,
        oldest_days=max(days, default=None),
        newest_days=min(days, default=None),
        weighted_avg_days=weighted,
        open_bill_count=len(positive),
        overdue_bill_count=len(overdue),
        has_credit_notes=bool(credit_notes),
        credit_note_value=round(-sum(d.outst for d in credit_notes), 2),
        max_single_bill=round(max((d.outst for d in positive), default=0.0), 2),
        oldest_bill_ref=oldest_doc.ref if oldest_doc else None,
        bucket=bucket,
        tone=tone,
        age_weight=weight,
        priority_score=round(collectable * weight, 2),
        exclusion_reasons=reasons,
    )


def build_all(result: ParseResult, flags_by_key: dict[str, set[str]] | None = None) -> dict[str, Snapshot]:
    flags_by_key = flags_by_key or {}
    return {p.name_key: build(p, flags_by_key.get(p.name_key, frozenset())) for p in result.parties}
