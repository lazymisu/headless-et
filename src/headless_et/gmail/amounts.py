"""Read money amounts from email text without floats or guesses.

Peruvian banks write ``S/ 1,234.50`` and ``US$ 15.49``; some templates use ``1.234,50``. The
amount verification for the Claude fallback relies on these functions: an amount is accepted only
if it can be read, by this code, from a substring of the email.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

# Longest tokens first so "US$" wins over "$" and "S/." over "S/".
_CURRENCY_TOKENS: list[tuple[str, str]] = [
    ("US$", "USD"),
    ("USD", "USD"),
    ("U$S", "USD"),
    ("S/.", "PEN"),
    ("S/", "PEN"),
    ("PEN", "PEN"),
    ("SOLES", "PEN"),
    ("DOLARES", "USD"),
    ("DÓLARES", "USD"),
    ("EUR", "EUR"),
    ("€", "EUR"),
    ("$", "USD"),  # In Peru a bare "$" on a card alert means US dollars.
]
_CURRENCY_RE = "|".join(re.escape(t) for t, _ in _CURRENCY_TOKENS)
_NUMBER_RE = r"\d{1,3}(?:[.,]\d{3})+(?:[.,]\d{1,2})?|\d+(?:[.,]\d{1,2})?"

MONEY_RE = re.compile(
    rf"(?<![A-Za-z])(?P<cur>{_CURRENCY_RE})\s*(?P<num>{_NUMBER_RE})(?!\d)"
    rf"|(?<![\d.,])(?P<num2>{_NUMBER_RE})\s*(?P<cur2>{_CURRENCY_RE})(?![A-Za-z])",
    re.IGNORECASE,
)


def currency_code(token: str) -> str | None:
    token = token.strip().upper()
    for text, code in _CURRENCY_TOKENS:
        if token == text.upper():
            return code
    return None


def parse_number(text: str) -> Decimal | None:
    """``"1,234.50"`` / ``"1.234,50"`` / ``"45.9"`` -> ``Decimal``."""
    text = text.strip()
    if not text or not re.fullmatch(r"[\d.,]+", text):
        return None
    last_dot, last_comma = text.rfind("."), text.rfind(",")
    decimal_sep = None
    if last_dot >= 0 or last_comma >= 0:
        sep_pos = max(last_dot, last_comma)
        decimals = len(text) - sep_pos - 1
        # A separator followed by exactly 3 digits is a thousands separator ("1,234").
        if decimals in (1, 2):
            decimal_sep = text[sep_pos]
    if decimal_sep:
        integer, _, fraction = text.rpartition(decimal_sep)
        integer = integer.replace(".", "").replace(",", "")
        normalized = f"{integer}.{fraction}"
    else:
        normalized = text.replace(".", "").replace(",", "")
    try:
        return Decimal(normalized)
    except InvalidOperation:
        return None


@dataclass(frozen=True)
class MoneyMention:
    amount: Decimal
    currency: str | None
    text: str


def parse_money(text: str) -> MoneyMention | None:
    """Parse one money expression (``"S/ 45.90"``, ``"US$15.49"``, ``"45.90 soles"``)."""
    match = MONEY_RE.search(text)
    if match:
        num = match.group("num") or match.group("num2")
        cur = match.group("cur") or match.group("cur2")
        amount = parse_number(num)
        if amount is not None:
            return MoneyMention(amount, currency_code(cur), match.group(0))
    bare = re.search(_NUMBER_RE, text)
    if bare:
        amount = parse_number(bare.group(0))
        if amount is not None:
            return MoneyMention(amount, None, bare.group(0))
    return None


def money_mentions(text: str) -> list[MoneyMention]:
    """Every amount written with a currency in ``text``."""
    found: list[MoneyMention] = []
    for match in MONEY_RE.finditer(text):
        num = match.group("num") or match.group("num2")
        cur = match.group("cur") or match.group("cur2")
        amount = parse_number(num)
        if amount is not None and amount > 0:
            found.append(MoneyMention(amount, currency_code(cur), match.group(0)))
    return found


def normalize_space(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()
