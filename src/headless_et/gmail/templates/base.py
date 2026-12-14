"""Deterministic per-bank templates.

A template recognises the notification emails of one bank (by sender, optionally subject) and
reads the movement with regular expressions. Adding a bank is adding a :class:`RegexTemplate`
(or any object with the :class:`BankTemplate` shape) and registering it in ``registry.py``.

``parse`` returns ``None`` when the email is from the bank but is not a card movement (a
promotion, a statement). It raises :class:`TemplateMismatch` when it looks like a movement but a
required field could not be read: the email then goes to the Claude fallback, which is verified,
instead of being dropped silently.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, time
from typing import Protocol
from zoneinfo import ZoneInfo

from ..amounts import parse_money
from ..models import CardCharge, ChargeKind, EmailMessage

_MONTHS = {
    "ene": 1, "enero": 1, "feb": 2, "febrero": 2, "mar": 3, "marzo": 3, "abr": 4, "abril": 4,
    "may": 5, "mayo": 5, "jun": 6, "junio": 6, "jul": 7, "julio": 7, "ago": 8, "agosto": 8,
    "set": 9, "sep": 9, "sept": 9, "setiembre": 9, "septiembre": 9, "oct": 10, "octubre": 10,
    "nov": 11, "noviembre": 11, "dic": 12, "diciembre": 12,
}  # fmt: skip


class TemplateMismatch(ValueError):
    """The email looks like a movement for this template, but a required field is missing."""


class BankTemplate(Protocol):
    name: str
    bank: str

    def matches(self, email: EmailMessage) -> bool: ...

    def parse(self, email: EmailMessage, tz: ZoneInfo) -> CardCharge | None: ...


def _fold(text: str) -> str:
    text = unicodedata.normalize("NFKD", text)
    return "".join(c for c in text if not unicodedata.combining(c)).lower()


def parse_spanish_datetime(text: str, tz: ZoneInfo) -> datetime | None:
    """Read dates like ``10/12/2026 13:45``, ``10 de diciembre de 2026 - 01:23 PM``,
    ``10 dic. 2026 1:23 p.m.`` or ``2026-12-10 13:45``. Naive times are in ``tz``."""
    folded = _fold(text)
    day = month = year = None
    if m := re.search(r"\b(\d{4})-(\d{2})-(\d{2})\b", folded):
        year, month, day = int(m[1]), int(m[2]), int(m[3])
    elif m := re.search(r"\b(\d{1,2})[/.-](\d{1,2})[/.-](\d{2,4})\b", folded):
        day, month, year = int(m[1]), int(m[2]), int(m[3])
    elif m := re.search(
        r"\b(\d{1,2})\s*(?:de\s+)?([a-z]{3,10})\.?\s*(?:de\s+|del\s+)?(\d{4})", folded
    ):
        day, year = int(m[1]), int(m[3])
        month = _MONTHS.get(m[2])
    if not (day and month and year):
        return None
    if year < 100:
        year += 2000
    clock = time(0, 0)
    rest = folded[m.end() :] if m else folded
    if t := re.search(r"(\d{1,2}):(\d{2})(?::(\d{2}))?\s*([ap])?\.?\s*m?\.?", rest):
        hour, minute = int(t[1]), int(t[2])
        if t[4] == "p" and hour < 12:
            hour += 12
        elif t[4] == "a" and hour == 12:
            hour = 0
        if hour < 24 and minute < 60:
            clock = time(hour, minute, int(t[3] or 0))
    try:
        return datetime.combine(datetime(year, month, day).date(), clock, tzinfo=tz)
    except ValueError:
        return None


def _field(pattern: re.Pattern[str] | None, text: str) -> str | None:
    if pattern is None:
        return None
    m = pattern.search(text)
    if not m:
        return None
    value = m.group("value") if "value" in pattern.groupindex else m.group(1)
    value = re.sub(r"\s+", " ", value).strip(" .:-")
    return value or None


@dataclass(frozen=True)
class RegexTemplate:
    """A template described by regular expressions over the email's plain text.

    Each field pattern uses a named group ``value`` (or the first group). Patterns are compiled
    with ``re.IGNORECASE | re.MULTILINE``.
    """

    name: str
    bank: str
    senders: tuple[str, ...]
    """Sender addresses or ``@domain`` suffixes (``"@notificacionesbcp.com.pe"``)."""
    movement_subject: str
    """Subject regex of a movement alert. Other emails from the bank are ignored."""
    amount: str
    merchant: str | None = None
    date: str | None = None
    card_last4: str | None = None
    operation_id: str | None = None
    refund_subject: str | None = None
    """Subject regex that marks the movement as a refund instead of a purchase."""
    default_currency: str | None = None
    _compiled: dict[str, re.Pattern[str] | None] = field(default_factory=dict, compare=False)

    def _re(self, name: str) -> re.Pattern[str] | None:
        if name not in self._compiled:
            pattern = getattr(self, name)
            self._compiled[name] = (
                re.compile(pattern, re.IGNORECASE | re.MULTILINE) if pattern else None
            )
        return self._compiled[name]

    @property
    def sender_domains(self) -> tuple[str, ...]:
        return self.senders

    def matches(self, email: EmailMessage) -> bool:
        sender = email.sender.lower()
        return any(
            sender.endswith(s.lower()) if s.startswith("@") else sender == s.lower()
            for s in self.senders
        )

    def parse(self, email: EmailMessage, tz: ZoneInfo) -> CardCharge | None:
        subject_re = self._re("movement_subject")
        if subject_re is None or not subject_re.search(email.subject):
            return None
        text = email.text
        amount_text = _field(self._re("amount"), text)
        money = parse_money(amount_text) if amount_text else None
        if money is None:
            raise TemplateMismatch(f"{self.name}: no amount in movement email")
        currency = money.currency or self.default_currency
        if currency is None:
            raise TemplateMismatch(f"{self.name}: amount without currency")
        warnings: list[str] = []
        occurred_at = None
        if (date_text := _field(self._re("date"), text)) is not None:
            occurred_at = parse_spanish_datetime(date_text, tz)
        if occurred_at is None:
            warnings.append("fecha tomada de la recepción del correo")
            occurred_at = email.received_at.astimezone(tz)
        last4 = _field(self._re("card_last4"), text)
        if last4:
            digits = re.sub(r"\D", "", last4)
            last4 = digits[-4:] if len(digits) >= 4 else None
        refund_re = self._re("refund_subject")
        kind = (
            ChargeKind.REFUND
            if refund_re is not None and refund_re.search(email.subject)
            else ChargeKind.PURCHASE
        )
        return CardCharge(
            kind=kind,
            amount=money.amount,
            currency=currency,
            amount_text=money.text,
            merchant=_field(self._re("merchant"), text),
            occurred_at=occurred_at,
            card_last4=last4,
            bank=self.bank,
            extractor=f"template:{self.name}",
            operation_id=_field(self._re("operation_id"), text),
            warnings=warnings,
        )
