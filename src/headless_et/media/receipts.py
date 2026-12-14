"""Receipt photo -> structured fields (Claude vision) -> checked reading.

The model only *reads* the receipt. Every amount comes back as text and is parsed and
cross-checked here (subtotal + tax + tip - discount = total, sum of items), so a misread
number is flagged to the user instead of being written.
"""

from __future__ import annotations

import base64
import logging
import re
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from typing import Protocol

import anthropic
from pydantic import BaseModel, Field, ValidationError

log = logging.getLogger(__name__)

DEFAULT_MODEL = "claude-opus-5-5"
# Claude rejects images over 5 MB (base64 counts more, but Telegram photos are far smaller).
MAX_IMAGE_BYTES = 5 * 1024 * 1024
SUPPORTED_IMAGE_TYPES = frozenset({"image/jpeg", "image/png", "image/webp", "image/gif"})
TOLERANCE = Decimal("0.02")


class ReceiptItem(BaseModel):
    description: str = Field(description="Item text as printed.")
    amount: str | None = Field(
        description="Line total as printed, digits with '.' as decimal separator, or null."
    )


class ReceiptExtraction(BaseModel):
    """What the model is allowed to return. Amounts are strings on purpose: parsed here."""

    is_receipt: bool = Field(
        description="True only if the image is a receipt, invoice, ticket or payment voucher."
    )
    merchant: str | None = Field(description="Business name as printed, or null.")
    date: str | None = Field(description="Purchase date as YYYY-MM-DD, or null if not legible.")
    currency: str | None = Field(
        description="ISO 4217 code (PEN, USD, EUR...) inferred from symbols like S/ or $."
    )
    total: str | None = Field(
        description="Grand total actually paid, digits with '.' as decimal separator, no "
        "thousands separators (e.g. 1234.50). Null if not legible."
    )
    subtotal: str | None = Field(description="Subtotal before tax, same format, or null.")
    tax: str | None = Field(description="Tax amount (IGV, IVA, VAT), same format, or null.")
    tip: str | None = Field(description="Tip / service charge, same format, or null.")
    discount: str | None = Field(description="Total discount as a positive number, or null.")
    items: list[ReceiptItem] = Field(description="Line items, empty if not legible.")
    unreadable: list[str] = Field(
        description="Names of fields that are present but hard to read (e.g. 'total')."
    )


class ReceiptExtractionError(Exception):
    """The model could not produce a usable extraction (refusal, bad output, API error)."""


class ReceiptExtractor(Protocol):
    async def extract(
        self, image: bytes, media_type: str, *, hint: str | None = None
    ) -> ReceiptExtraction: ...


SYSTEM_PROMPT = """\
You read photos of purchase receipts for a personal bookkeeping app in Peru. Transcribe \
what is printed; never estimate or compute a value that is not printed. If a field is \
not legible, return null for it and list it in `unreadable`. Amounts use '.' as decimal \
separator and no thousands separator. `total` is the final amount paid (after taxes, \
tips and discounts). Prices in Peru are usually in soles (S/ -> PEN). Dates on Peruvian \
receipts are day/month/year."""


class ClaudeReceiptExtractor:
    """Structured extraction with the Claude API (vision + structured outputs)."""

    def __init__(
        self,
        client: anthropic.AsyncAnthropic,
        *,
        model: str = DEFAULT_MODEL,
        effort: str = "medium",
    ) -> None:
        self._client = client
        self._model = model
        self._effort = effort

    async def extract(
        self, image: bytes, media_type: str, *, hint: str | None = None
    ) -> ReceiptExtraction:
        prompt = "Extract the receipt fields from this photo."
        if hint:
            prompt += f"\nThe user's caption (may help with context): {hint}"
        try:
            response = await self._client.beta.messages.parse(
                model=self._model,
                max_tokens=16000,
                # Retry on a substitute model if a safety classifier declines the request.
                betas=["server-side-fallback-2026-07-01"],
                fallbacks="default",
                output_config={"effort": self._effort},
                output_format=ReceiptExtraction,
                system=SYSTEM_PROMPT,
                messages=[
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "image",
                                "source": {
                                    "type": "base64",
                                    "media_type": media_type,
                                    "data": base64.standard_b64encode(image).decode(),
                                },
                            },
                            {"type": "text", "text": prompt},
                        ],
                    }
                ],
            )
        except (anthropic.APIError, ValidationError, ValueError) as exc:
            raise ReceiptExtractionError(str(exc)) from exc
        log.info(
            "receipt extraction model=%s stop=%s in=%s out=%s",
            response.model,
            response.stop_reason,
            response.usage.input_tokens,
            response.usage.output_tokens,
        )
        if response.stop_reason != "end_turn" or response.parsed_output is None:
            raise ReceiptExtractionError(f"no extraction (stop_reason={response.stop_reason})")
        return response.parsed_output


# ---------------------------------------------------------------------- validation

_AMOUNT = re.compile(r"^\d+(\.\d{1,2})?$")
_CURRENCY = re.compile(r"^[A-Z]{3}$")


def parse_amount(raw: str | None) -> Decimal | None:
    """Strict: only ``1234`` or ``1234.5``/``1234.50``. Anything else counts as unreadable."""
    if raw is None:
        return None
    text = raw.strip().replace(" ", "")
    if not _AMOUNT.match(text):
        return None
    try:
        return Decimal(text)
    except InvalidOperation:
        return None


def _money(value: Decimal) -> str:
    return f"{value:,.2f}"


@dataclass(frozen=True)
class ReceiptReading:
    """A checked receipt, ready to become a draft. ``warnings`` must be shown to the user."""

    amount: Decimal
    currency: str
    date: date
    merchant: str | None
    items: list[tuple[str, Decimal | None]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


class ReceiptRejected(Exception):
    """The photo cannot become a draft (not a receipt, no legible total)."""


def check_receipt(ex: ReceiptExtraction, *, today: date, default_currency: str) -> ReceiptReading:
    if not ex.is_receipt:
        raise ReceiptRejected("No parece un recibo o comprobante de pago.")
    total = parse_amount(ex.total)
    if total is None or total <= 0:
        raise ReceiptRejected("No pude leer el total del recibo con seguridad.")

    warnings: list[str] = []
    if "total" in ex.unreadable:
        warnings.append("El total se leía con dificultad: compáralo con la foto.")

    currency = (ex.currency or "").strip().upper()
    if not _CURRENCY.match(currency):
        currency = default_currency
        warnings.append(f"No vi la moneda; asumí {default_currency}.")

    receipt_date: date | None = None
    if ex.date:
        try:
            receipt_date = date.fromisoformat(ex.date.strip())
        except ValueError:
            receipt_date = None
    if receipt_date is None:
        receipt_date = today
        warnings.append("No pude leer la fecha; usé la de hoy.")
    elif receipt_date > today:
        warnings.append(
            f"La fecha leída ({receipt_date:%d/%m/%Y}) está en el futuro; usé la de hoy."
        )
        receipt_date = today
    elif receipt_date < today - timedelta(days=365):
        warnings.append(f"La fecha leída ({receipt_date:%d/%m/%Y}) tiene más de un año.")

    parts = {k: parse_amount(getattr(ex, k)) for k in ("subtotal", "tax", "tip", "discount")}
    for name, raw in (("subtotal", ex.subtotal), ("tax", ex.tax), ("tip", ex.tip)):
        if raw is not None and parts[name] is None:
            warnings.append(f"No pude leer bien un importe del recibo ({raw!r}).")
    subtotal, tax, tip, discount = (parts[k] for k in ("subtotal", "tax", "tip", "discount"))
    if subtotal is not None and (tax is not None or tip is not None or discount is not None):
        expected = subtotal + (tax or 0) + (tip or 0) - (discount or 0)
        if abs(expected - total) > TOLERANCE:
            warnings.append(
                f"Los importes no cuadran: subtotal+impuestos+propina-descuento = "
                f"{_money(expected)}, pero el total leído es {_money(total)}."
            )

    items = [(i.description.strip(), parse_amount(i.amount)) for i in ex.items]
    if items and all(a is not None for _, a in items):
        items_sum = sum((a for _, a in items if a is not None), Decimal(0))
        # Items can be listed with or without tax; accept either subtotal or total.
        targets = [t for t in (subtotal, total, total + (discount or 0)) if t is not None]
        if not any(abs(items_sum - t) <= TOLERANCE for t in targets):
            warnings.append(
                f"La suma de los ítems ({_money(items_sum)}) no coincide con el total "
                f"({_money(total)})."
            )

    merchant = (ex.merchant or "").strip() or None
    return ReceiptReading(
        amount=total,
        currency=currency,
        date=receipt_date,
        merchant=merchant,
        items=items,
        warnings=warnings,
    )
