"""Claude fallback for card emails no template can read.

Claude does not hand back numbers. It points at the exact text in the email where the amount,
date, merchant and card are written (``*_quote`` fields); this module checks that every quote is
literally in the email and reads the values from it with the same code the templates use. If the
amount quote is not in the email, or has no currency, nothing is recorded.
"""

from __future__ import annotations

import logging
import re
import unicodedata
from dataclasses import dataclass
from typing import Literal, Protocol
from zoneinfo import ZoneInfo

import anthropic
from pydantic import BaseModel, Field

from .amounts import parse_money
from .models import CardCharge, ChargeKind, EmailMessage
from .templates import parse_spanish_datetime

log = logging.getLogger(__name__)

DEFAULT_MODEL = "claude-opus-5-5"


class RawExtraction(BaseModel):
    """What Claude returns: quotes from the email, not computed values."""

    is_card_movement: bool = Field(
        description="True only if the email reports one completed charge or refund on a card."
    )
    kind: Literal["purchase", "refund", "other"] = Field(
        description="purchase = consumo/compra/cargo; refund = devolución/extorno; other = any "
        "other movement (payment of the card, cash withdrawal, transfer, declined charge)."
    )
    amount_quote: str | None = Field(
        description="Exact text copied from the email with the movement amount and its currency, "
        "e.g. 'S/ 45.90' or 'US$ 15.49'. Never the available balance or credit line."
    )
    merchant_quote: str | None = Field(
        description="Exact text copied from the email naming the merchant, or null."
    )
    date_quote: str | None = Field(
        description="Exact text copied from the email with the date (and time if present) of "
        "the movement, or null."
    )
    card_quote: str | None = Field(
        description="Exact text copied from the email with the card's last digits, or null."
    )


class Extractor(Protocol):
    async def extract(self, email: EmailMessage) -> RawExtraction | None: ...


class ExtractionRejected(ValueError):
    """Claude's answer could not be verified against the email. Nothing must be written."""


_SYSTEM = """You read bank notification emails for a personal bookkeeping system in Peru.
Decide whether the email reports one completed card movement (a purchase or a refund) and, if
it does, copy the exact text where each detail is written. Copy text verbatim from the email,
character by character, including the currency symbol; do not compute, convert, round or
reformat anything. The movement amount is the charge itself, never an available balance,
credit line, minimum payment or promotional figure. If something is not in the email, use null.
Promotions, statements, declined charges and security notices are not card movements."""


def _fold(text: str) -> str:
    text = unicodedata.normalize("NFKC", text)
    return re.sub(r"\s+", " ", text).strip().casefold()


def _quote_in(quote: str | None, haystack: str) -> bool:
    return bool(quote) and _fold(quote or "") in haystack


def verify(raw: RawExtraction, email: EmailMessage, tz: ZoneInfo) -> CardCharge | None:
    """Turn a :class:`RawExtraction` into a :class:`CardCharge` using only the email's text.

    Returns ``None`` if Claude says it is not a card purchase/refund. Raises
    :class:`ExtractionRejected` if the amount cannot be verified.
    """
    if not raw.is_card_movement or raw.kind == "other":
        return None
    haystack = _fold(f"{email.subject}\n{email.text}")
    if not raw.amount_quote or not _quote_in(raw.amount_quote, haystack):
        raise ExtractionRejected(f"amount quote not found in email: {raw.amount_quote!r}")
    money = parse_money(raw.amount_quote)
    if money is None or money.amount <= 0:
        raise ExtractionRejected(f"no amount in quote: {raw.amount_quote!r}")
    if money.currency is None:
        raise ExtractionRejected(f"amount quote has no currency: {raw.amount_quote!r}")

    warnings = ["extraído con IA; revisa el comercio y la fecha"]
    occurred_at = None
    if _quote_in(raw.date_quote, haystack):
        occurred_at = parse_spanish_datetime(raw.date_quote or "", tz)
    if occurred_at is None:
        warnings.append("fecha tomada de la recepción del correo")
        occurred_at = email.received_at.astimezone(tz)

    merchant = None
    if _quote_in(raw.merchant_quote, haystack):
        merchant = re.sub(r"\s+", " ", raw.merchant_quote or "").strip(" .,:;-") or None
    elif raw.merchant_quote:
        warnings.append("el comercio indicado no aparece en el correo; se omitió")

    last4 = None
    if _quote_in(raw.card_quote, haystack):
        digits = re.findall(r"\d{4}", raw.card_quote or "")
        last4 = digits[-1] if digits else None

    return CardCharge(
        kind=ChargeKind.REFUND if raw.kind == "refund" else ChargeKind.PURCHASE,
        amount=money.amount,
        currency=money.currency,
        amount_text=money.text,
        merchant=merchant,
        occurred_at=occurred_at,
        card_last4=last4,
        bank=email.sender_domain,
        extractor="claude",
        warnings=warnings,
    )


@dataclass
class ClaudeExtractor:
    """Ask Claude for quotes with structured outputs. Requires ``ANTHROPIC_API_KEY``."""

    client: anthropic.AsyncAnthropic
    model: str = DEFAULT_MODEL
    max_chars: int = 20_000

    async def extract(self, email: EmailMessage) -> RawExtraction | None:
        body = email.text
        if len(body) > self.max_chars:
            # Card alerts are short; a body this long is a newsletter, not an alert.
            log.info("gmail %s: body too long for extraction (%d chars)", email.gmail_id, len(body))
            return None
        response = await self.client.beta.messages.parse(
            model=self.model,
            max_tokens=16000,
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
            output_config={"effort": "low"},
            system=_SYSTEM,
            messages=[
                {
                    "role": "user",
                    "content": (
                        f"From: {email.sender}\nSubject: {email.subject}\n"
                        f"Date: {email.received_at.isoformat()}\n\n{body}"
                    ),
                }
            ],
            output_format=RawExtraction,
        )
        if response.stop_reason == "refusal":
            log.warning("gmail %s: extraction refused", email.gmail_id)
            return None
        return response.parsed_output
