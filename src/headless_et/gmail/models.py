"""What the Gmail ingestion reads (an email) and what it extracts (a card movement)."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from enum import StrEnum


@dataclass(frozen=True)
class EmailMessage:
    """One Gmail message, decoded. ``raw`` is the RFC 822 source, kept as evidence."""

    gmail_id: str
    message_id: str | None
    """RFC 822 ``Message-ID`` header, used to link back to the email in Gmail."""
    sender: str
    """Address only, lowercased (``notificaciones@notificacionesbcp.com.pe``)."""
    subject: str
    received_at: datetime
    text: str
    """Plain-text body; HTML bodies are converted to text."""
    raw: bytes = b""

    @property
    def sender_domain(self) -> str:
        return self.sender.rsplit("@", 1)[-1]


class ChargeKind(StrEnum):
    PURCHASE = "purchase"
    """Consumo / compra con la tarjeta: a withdrawal from the card account."""
    REFUND = "refund"
    """Devolución / extorno: money back into the card account."""


@dataclass(frozen=True)
class CardCharge:
    """A card movement read from an email, every figure taken from the email text."""

    kind: ChargeKind
    amount: Decimal
    currency: str
    amount_text: str
    """The exact substring of the email the amount was read from (``"S/ 45.90"``)."""
    merchant: str | None
    occurred_at: datetime
    card_last4: str | None
    bank: str
    extractor: str
    """``template:<name>`` or ``claude``."""
    operation_id: str | None = None
    warnings: list[str] = field(default_factory=list)
