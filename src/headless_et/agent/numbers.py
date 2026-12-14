"""Find the numbers in a text and check that each one came from code or from the user.

This is how the agent enforces its core rule: no figure in an answer may be made up by the
model. Every amount, count or percentage in the final answer must appear in a tool result
(computed by code from the ledger), in something the user wrote, or in an earlier answer that
already passed this check.

Numbers are compared as values, not strings, so "S/ 1,234.50", "1234.5" and "1.234,50" match.
A token whose separators are ambiguous ("1,234") yields every value it could mean.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation

# Dates are not figures: drop them before looking for numbers.
_DATE_RE = re.compile(
    r"\b\d{4}-\d{1,2}-\d{1,2}\b"  # 2026-12-13
    r"|\b\d{1,2}/\d{1,2}(?:/\d{2,4})?\b"  # 13/12, 13/12/2026
    r"|\b\d{1,2}:\d{2}\b"  # 14:30
)
_NUMBER_RE = re.compile(
    r"(?P<prefix>(?:s/\.?|us\$|\$|€)\s?)?"
    r"(?<![\w.,])(?P<num>-?\d[\d.,]*\d|-?\d)(?=k\b|[^\w]|$)"
    r"(?P<suffix>\s?(?:%|mil\b|k\b|soles\b|sol\b|pen\b|usd\b|d[oó]lares\b|euros?\b|eur\b))?",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class NumberToken:
    text: str
    values: frozenset[Decimal]
    money_like: bool
    """Has a currency mark, a percent sign or decimals: never treated as a harmless count."""


def _interpretations(raw: str, *, money: bool = False) -> set[Decimal]:
    neg = raw.startswith("-")
    raw = raw.lstrip("-")
    candidates: set[str] = set()
    if "," not in raw and "." not in raw:
        candidates.add(raw)
    else:
        last_sep = max(raw.rfind(","), raw.rfind("."))
        tail = raw[last_sep + 1 :]
        head = raw[:last_sep]
        # Read the last separator as decimal point (if 1-2 digits follow, or 3 when it is the
        # only separator) and every other separator as thousands.
        # Money never has three decimals: "S/ 7,000" is seven thousand.
        if len(tail) <= 2 or (len(tail) == 3 and not money and not re.search(r"[.,]", head)):
            candidates.add(re.sub(r"[.,]", "", head) + "." + tail)
        # Read every separator as thousands ("1,234", "1.234.567").
        if re.fullmatch(r"\d{1,3}([.,]\d{3})+", raw):
            candidates.add(re.sub(r"[.,]", "", raw))
    values: set[Decimal] = set()
    for c in candidates:
        try:
            v = Decimal(c)
        except InvalidOperation:
            continue
        values.add(-v if neg else v)
    return values


def extract_numbers(text: str, *, drop_dates: bool = True) -> list[NumberToken]:
    if drop_dates:
        text = _DATE_RE.sub(" ", text)
    tokens: list[NumberToken] = []
    for m in _NUMBER_RE.finditer(text):
        suffix = (m.group("suffix") or "").strip().lower()
        currency = bool(m.group("prefix")) or suffix not in {"", "%", "mil", "k"}
        values = _interpretations(m.group("num"), money=currency)
        if not values:
            continue
        if suffix in {"mil", "k"}:
            values = {v * 1000 for v in values}
        has_decimals = any(v != v.to_integral_value() for v in values)
        money_like = bool(m.group("prefix")) or (bool(suffix) and suffix not in {"mil", "k"})
        tokens.append(
            NumberToken(
                text=m.group(0).strip(),
                values=frozenset(v.normalize() for v in values),
                money_like=money_like or has_decimals,
            )
        )
    return tokens


def number_values(text: str) -> set[Decimal]:
    """Every value any number in ``text`` could mean (dates included as numbers too)."""
    out: set[Decimal] = set()
    for token in extract_numbers(text, drop_dates=False):
        out |= token.values
    for token in extract_numbers(text):
        out |= token.values
    return out


def _harmless(token: NumberToken, today: date) -> bool:
    """Plain small integers (days, months, list numbering) and nearby years."""
    if token.money_like or len(token.values) != 1:
        return False
    (v,) = token.values
    if v != v.to_integral_value():
        return False
    return 0 <= v <= 31 or today.year - 3 <= v <= today.year + 3


def ungrounded_numbers(answer: str, allowed: set[Decimal], *, today: date) -> list[str]:
    """Numbers in ``answer`` that match no value in ``allowed``. Empty list = grounded."""
    allowed = {v.normalize() for v in allowed}
    allowed |= {abs(v) for v in allowed}
    bad: list[str] = []
    for token in extract_numbers(answer):
        if _harmless(token, today):
            continue
        if not any(v.normalize() in allowed or abs(v).normalize() in allowed for v in token.values):
            bad.append(token.text)
    return bad


def user_amount_is_grounded(amount: Decimal, user_texts: list[str]) -> bool:
    """True when the user actually wrote this amount (in any common notation)."""
    target = amount.normalize()
    return any(target in number_values(t) for t in user_texts)
