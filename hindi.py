"""Say figures the way a Mumbai trader does: Hindi words, and months or years instead of days.

The agent is handed ready-made phrases instead of digits, so it never has to convert a number
itself. Hindi numerals 1-99 are irregular (उनासी, निन्यानवे), which is exactly where a language
model slips. Amounts are always exact: the business does not want them rounded off.

    python3 hindi.py      # self-check
"""
from __future__ import annotations

# 0-99. Every one of these is its own word in Hindi; there is no pattern to generate them from.
_WORDS = (
    "शून्य", "एक", "दो", "तीन", "चार", "पाँच", "छह", "सात", "आठ", "नौ",
    "दस", "ग्यारह", "बारह", "तेरह", "चौदह", "पंद्रह", "सोलह", "सत्रह", "अठारह", "उन्नीस",
    "बीस", "इक्कीस", "बाईस", "तेईस", "चौबीस", "पच्चीस", "छब्बीस", "सत्ताईस", "अट्ठाईस", "उनतीस",
    "तीस", "इकतीस", "बत्तीस", "तैंतीस", "चौंतीस", "पैंतीस", "छत्तीस", "सैंतीस", "अड़तीस", "उनतालीस",
    "चालीस", "इकतालीस", "बयालीस", "तैंतालीस", "चवालीस", "पैंतालीस", "छियालीस", "सैंतालीस", "अड़तालीस", "उनचास",
    "पचास", "इक्यावन", "बावन", "तिरेपन", "चौवन", "पचपन", "छप्पन", "सत्तावन", "अट्ठावन", "उनसठ",
    "साठ", "इकसठ", "बासठ", "तिरसठ", "चौंसठ", "पैंसठ", "छियासठ", "सड़सठ", "अड़सठ", "उनहत्तर",
    "सत्तर", "इकहत्तर", "बहत्तर", "तिहत्तर", "चौहत्तर", "पचहत्तर", "छिहत्तर", "सतहत्तर", "अठहत्तर", "उनासी",
    "अस्सी", "इक्यासी", "बयासी", "तिरासी", "चौरासी", "पचासी", "छियासी", "सतासी", "अट्ठासी", "नवासी",
    "नब्बे", "इक्यानवे", "बानवे", "तिरानवे", "चौरानवे", "पचानवे", "छियानवे", "सत्तानवे", "अट्ठानवे", "निन्यानवे",
)
assert len(_WORDS) == 100


def _half_up(x: float) -> int:
    """Python's round() rounds halves to even (round(4.5) == 4); money and months shouldn't."""
    return int(x + 0.5)


def number(n: int) -> str:
    """Indian place values: 164524 -> एक लाख चौंसठ हज़ार पाँच सौ चौबीस."""
    n = int(n)
    if n < 0:
        return "माइनस " + number(-n)
    if n < 100:
        return _WORDS[n]
    crore, n = divmod(n, 10**7)
    lakh, n = divmod(n, 10**5)
    thousand, n = divmod(n, 1000)
    hundred, rest = divmod(n, 100)
    parts = []
    if crore:
        parts.append(f"{number(crore)} करोड़")
    if lakh:
        parts.append(f"{_WORDS[lakh]} लाख")
    if thousand:
        parts.append(f"{_WORDS[thousand]} हज़ार")
    if hundred:
        parts.append(f"{_WORDS[hundred]} सौ")
    if rest:
        parts.append(_WORDS[rest])
    return " ".join(parts)


def rupees(amount: float) -> str:
    """The exact figure, never rounded: 95550 -> पचानवे हज़ार पाँच सौ पचास रुपये."""
    return f"{number(_half_up(amount))} रुपये"


def duration(days: int | None) -> str:
    """Days overdue as a period, never a day count: 155 -> पाँच महीने, 590 -> डेढ़ साल.

    Written to follow "से": "पाँच महीने से pending है".
    """
    if not days or days <= 0:
        return "कुछ समय"
    if days < 21:
        return "कुछ हफ़्तों"
    months = max(1, _half_up(days / 30.44))
    if months < 12:
        return f"{number(months)} महीने"
    years, half = divmod(_half_up(months / 6), 2)     # nearest half year
    if not half:
        return f"{number(years)} साल"
    if years == 1:
        return "डेढ़ साल"
    if years == 2:
        return "ढाई साल"
    return f"साढ़े {number(years)} साल"


if __name__ == "__main__":
    assert number(0) == "शून्य" and number(79) == "उनासी" and number(99) == "निन्यानवे"
    assert number(100) == "एक सौ" and number(1000) == "एक हज़ार" and number(1_00_000) == "एक लाख"
    assert number(1_64_524) == "एक लाख चौंसठ हज़ार पाँच सौ चौबीस"
    assert number(2_50_00_000) == "दो करोड़ पचास लाख"
    assert rupees(95_550) == "पचानवे हज़ार पाँच सौ पचास रुपये"
    assert rupees(98_000) == "अट्ठानवे हज़ार रुपये"          # exact, not "एक लाख"
    assert rupees(25_838) == "पच्चीस हज़ार आठ सौ अड़तीस रुपये"

    assert duration(155) == "पाँच महीने"                    # the brief's example
    assert duration(10) == "कुछ हफ़्तों" and duration(30) == "एक महीने"
    assert duration(326) == "ग्यारह महीने" and duration(360) == "एक साल"
    assert duration(590) == "डेढ़ साल" and duration(769) == "दो साल"
    assert duration(846) == "ढाई साल" and duration(1_300) == "साढ़े तीन साल"
    print("OK  Hindi numbers, months/years")
