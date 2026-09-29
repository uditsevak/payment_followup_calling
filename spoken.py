"""Figures as the agent says them: English words, Indian numbering, months or years instead of days.

The rest of the call is Hindi; only the figures are English, the way a Mumbai trader mixes them
("आपके two bill का ninety five thousand five hundred fifty rupees ... से pending है").
The agent gets ready-made words, never digits, so it can't misread or round a figure.
Amounts are always exact: the business does not want them rounded off.

    python3 spoken.py      # self-check
"""
from __future__ import annotations

_ONES = ("zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten",
         "eleven", "twelve", "thirteen", "fourteen", "fifteen", "sixteen", "seventeen", "eighteen",
         "nineteen")
_TENS = ("", "", "twenty", "thirty", "forty", "fifty", "sixty", "seventy", "eighty", "ninety")


def _half_up(x: float) -> int:
    """Python's round() rounds halves to even (round(4.5) == 4); money and months shouldn't."""
    return int(x + 0.5)


def _below_100(n: int) -> str:
    if n < 20:
        return _ONES[n]
    tens, ones = divmod(n, 10)
    return _TENS[tens] + (f" {_ONES[ones]}" if ones else "")


def number(n: int) -> str:
    """Indian place values: 164524 -> one lakh sixty four thousand five hundred twenty four."""
    n = int(n)
    if n < 0:
        return "minus " + number(-n)
    if n < 100:
        return _below_100(n)
    crore, n = divmod(n, 10**7)
    lakh, n = divmod(n, 10**5)
    thousand, n = divmod(n, 1000)
    hundred, rest = divmod(n, 100)
    parts = []
    if crore:
        parts.append(f"{number(crore)} crore")
    if lakh:
        parts.append(f"{_below_100(lakh)} lakh")
    if thousand:
        parts.append(f"{_below_100(thousand)} thousand")
    if hundred:
        parts.append(f"{_ONES[hundred]} hundred")
    if rest:
        parts.append(_below_100(rest))
    return " ".join(parts)


def rupees(amount: float) -> str:
    """The exact figure, never rounded: 95550 -> ninety five thousand five hundred fifty rupees."""
    return f"{number(_half_up(amount))} rupees"


def duration(days: int | None) -> str:
    """Days overdue as a period, never a day count: 155 -> five months, 590 -> one and a half years.

    Written to follow "से": "five months से pending है".
    """
    if not days or days <= 0:
        return "some time"
    if days < 21:
        return "a few weeks"
    months = max(1, _half_up(days / 30.44))
    if months < 12:
        return "one month" if months == 1 else f"{number(months)} months"
    years, half = divmod(_half_up(months / 6), 2)     # nearest half year
    if half:
        return f"{number(years)} and a half years"
    return "one year" if years == 1 else f"{number(years)} years"


def ago(days: int) -> str:
    """How long ago an earlier call was: 1 -> yesterday, 8 -> eight days ago, 21 -> three weeks ago."""
    if days <= 0:
        return "earlier today"
    if days == 1:
        return "yesterday"
    if days < 14:
        return f"{number(days)} days ago"
    if days < 60:
        weeks = _half_up(days / 7)
        return "one week ago" if weeks == 1 else f"{number(weeks)} weeks ago"
    return f"{duration(days)} ago"


def within(days: int) -> str:
    """A promised payment window: 5 -> within five days."""
    if days <= 0:
        return "the same day"
    return "within one day" if days == 1 else f"within {number(days)} days"


if __name__ == "__main__":
    assert ago(0) == "earlier today" and ago(1) == "yesterday" and ago(8) == "eight days ago"
    assert ago(21) == "three weeks ago" and ago(90) == "three months ago"
    assert within(5) == "within five days" and within(1) == "within one day"

    assert number(0) == "zero" and number(79) == "seventy nine" and number(99) == "ninety nine"
    assert number(100) == "one hundred" and number(1000) == "one thousand" and number(1_00_000) == "one lakh"
    assert number(1_64_524) == "one lakh sixty four thousand five hundred twenty four"
    assert number(2_50_00_000) == "two crore fifty lakh"
    assert rupees(95_550) == "ninety five thousand five hundred fifty rupees"
    assert rupees(98_000) == "ninety eight thousand rupees"         # exact, not "one lakh"
    assert rupees(25_838) == "twenty five thousand eight hundred thirty eight rupees"

    assert duration(155) == "five months"                           # never "155 days"
    assert duration(10) == "a few weeks" and duration(30) == "one month"
    assert duration(326) == "eleven months" and duration(360) == "one year"
    assert duration(590) == "one and a half years" and duration(769) == "two years"
    assert duration(846) == "two and a half years" and duration(1_300) == "three and a half years"
    print("OK  English figures, Indian numbering, months/years")
