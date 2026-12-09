"""Amounts in words, as the old Al-Burhan prints wrote them (mirrors the frontend's words.ts):
"One Thousand Six Hundred Nine Dinars And Four Hundred Fifty Fils"."""

from decimal import ROUND_HALF_UP, Decimal

ONES = [
    "Zero", "One", "Two", "Three", "Four", "Five", "Six", "Seven", "Eight", "Nine", "Ten",
    "Eleven", "Twelve", "Thirteen", "Fourteen", "Fifteen", "Sixteen", "Seventeen", "Eighteen",
    "Nineteen",
]  # fmt: skip
TENS = ["", "", "Twenty", "Thirty", "Forty", "Fifty", "Sixty", "Seventy", "Eighty", "Ninety"]
SCALES = [(1_000_000_000, "Billion"), (1_000_000, "Million"), (1_000, "Thousand")]
UNITS = {
    "KWD": ("Dinars", "Fils", 3),
    "BHD": ("Dinars", "Fils", 3),
    "OMR": ("Rials", "Baisa", 3),
    "AED": ("Dirhams", "Fils", 2),
    "SAR": ("Riyals", "Halalas", 2),
    "QAR": ("Riyals", "Dirhams", 2),
    "EGP": ("Pounds", "Piastres", 2),
    "CNY": ("Yuan", "Fen", 2),
    "USD": ("Dollars", "Cents", 2),
    "EUR": ("Euros", "Cents", 2),
}


def _below_thousand(value: int) -> str:
    parts = []
    hundreds, rest = divmod(value, 100)
    if hundreds:
        parts.append(f"{ONES[hundreds]} Hundred")
    if rest >= 20:
        parts.append(f"{TENS[rest // 10]} {ONES[rest % 10]}" if rest % 10 else TENS[rest // 10])
    elif rest or not hundreds:
        parts.append(ONES[rest])
    return " ".join(parts)


def number_in_words(value: int) -> str:
    left = abs(int(value))
    if left == 0:
        return "Zero"
    parts = []
    for size, name in SCALES:
        if left >= size:
            parts.append(f"{_below_thousand(left // size)} {name}")
            left %= size
    if left:
        parts.append(_below_thousand(left))
    return " ".join(parts)


def amount_in_words(amount, currency: str) -> str:
    main, small, digits = UNITS.get(currency, (currency, "Cents", 2))
    fixed = abs(Decimal(str(amount or 0))).quantize(
        Decimal(1).scaleb(-digits), rounding=ROUND_HALF_UP
    )
    whole, _, fraction = f"{fixed:f}".partition(".")
    return f"{number_in_words(int(whole))} {main} And {number_in_words(int(fraction or 0))} {small}"
