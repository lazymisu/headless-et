"""Turn a Telegram photo or voice message into an expense proposal for the draft flow."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any, Literal

from headless_et.media.receipts import (
    MAX_IMAGE_BYTES,
    SUPPORTED_IMAGE_TYPES,
    ReceiptExtractionError,
    ReceiptExtractor,
    ReceiptRejected,
    check_receipt,
)
from headless_et.media.telegram_files import FileSource, FileTooLarge
from headless_et.media.transcription import Transcriber, TranscriptionError
from headless_et.telegram.models import Evidence
from headless_et.telegram.parser import ParseError, parse_expense

log = logging.getLogger(__name__)

MediaKind = Literal["photo", "voice"]
_MAX_ITEMS_SHOWN = 8


def media_kind(message: dict[str, Any]) -> MediaKind | None:
    if message.get("photo"):
        return "photo"
    doc = message.get("document") or {}
    if (doc.get("mime_type") or "") in SUPPORTED_IMAGE_TYPES:
        return "photo"
    if message.get("voice") or message.get("audio"):
        return "voice"
    return None


@dataclass(frozen=True)
class MediaProposal:
    amount: Decimal
    currency: str
    description: str
    date: date
    source: MediaKind
    source_text: str
    """What goes to the Firefly notes: the transcript, or a summary of the receipt."""
    evidence: Evidence
    merchant: str | None = None
    details: list[str] = field(default_factory=list)
    """Extra lines for the draft message (items, transcript, warnings)."""


class MediaRejected(Exception):
    """The file cannot become a draft. ``str(exc)`` is the message for the user."""


def _evidence(message: dict[str, Any], kind: MediaKind) -> Evidence:
    mid = message["message_id"]
    if kind == "photo":
        if message.get("photo"):
            # Telegram sends several sizes, smallest first.
            biggest = max(message["photo"], key=lambda p: p.get("file_size") or 0)
            return Evidence(
                file_id=biggest["file_id"], filename=f"recibo-{mid}.jpg", mime_type="image/jpeg"
            )
        doc = message["document"]
        ext = doc["mime_type"].split("/")[-1]
        return Evidence(
            file_id=doc["file_id"],
            filename=doc.get("file_name") or f"recibo-{mid}.{ext}",
            mime_type=doc["mime_type"],
        )
    if message.get("voice"):
        voice = message["voice"]
        return Evidence(
            file_id=voice["file_id"],
            filename=f"nota-de-voz-{mid}.ogg",
            mime_type=voice.get("mime_type") or "audio/ogg",
        )
    audio = message["audio"]
    return Evidence(
        file_id=audio["file_id"],
        filename=audio.get("file_name") or f"audio-{mid}",
        mime_type=audio.get("mime_type") or "application/octet-stream",
    )


class MediaIngestor:
    def __init__(
        self,
        files: FileSource,
        *,
        receipts: ReceiptExtractor | None,
        transcriber: Transcriber | None,
        default_currency: str,
    ) -> None:
        self.files = files
        self._receipts = receipts
        self._transcriber = transcriber
        self._default_currency = default_currency

    def can_read(self, kind: MediaKind) -> bool:
        return (self._receipts if kind == "photo" else self._transcriber) is not None

    async def _download(self, evidence: Evidence) -> bytes:
        try:
            return await self.files.download(evidence.file_id)
        except FileTooLarge as exc:
            raise MediaRejected("El archivo es demasiado grande para leerlo.") from exc

    async def read(self, message: dict[str, Any], *, today: date) -> MediaProposal:
        kind = media_kind(message)
        if kind is None or not self.can_read(kind):
            raise MediaRejected("Todavía no puedo leer este tipo de archivo.")
        evidence = _evidence(message, kind)
        if kind == "photo":
            return await self._read_receipt(message, evidence, today)
        return await self._read_voice(evidence, today)

    async def _read_receipt(
        self, message: dict[str, Any], evidence: Evidence, today: date
    ) -> MediaProposal:
        assert self._receipts is not None
        image = await self._download(evidence)
        if len(image) > MAX_IMAGE_BYTES:
            raise MediaRejected("La imagen pesa más de 5 MB. Envíala como foto, no como archivo.")
        caption = (message.get("caption") or "").strip() or None
        try:
            extraction = await self._receipts.extract(image, evidence.mime_type, hint=caption)
            reading = check_receipt(
                extraction, today=today, default_currency=self._default_currency
            )
        except ReceiptExtractionError as exc:
            log.warning("receipt extraction failed: %s", exc)
            raise MediaRejected(
                "No pude leer el recibo ahora. Prueba otra foto o escríbeme el gasto."
            ) from exc
        except ReceiptRejected as exc:
            raise MediaRejected(f"{exc} Prueba con otra foto o escríbeme el gasto.") from exc

        details: list[str] = []
        if reading.items:
            details.append("Ítems:")
            for desc, amount in reading.items[:_MAX_ITEMS_SHOWN]:
                details.append(f"  • {desc}" + (f" {amount:,.2f}" if amount is not None else ""))
            if len(reading.items) > _MAX_ITEMS_SHOWN:
                details.append(f"  … y {len(reading.items) - _MAX_ITEMS_SHOWN} más")
        details += [f"⚠️ {w}" for w in reading.warnings]
        details.append("Leí esto de la foto: revisa monto y fecha antes de confirmar.")

        summary = ", ".join(
            x
            for x in (
                reading.merchant,
                f"{reading.currency} {reading.amount:.2f}",
                reading.date.isoformat(),
                f"{len(reading.items)} ítems" if reading.items else None,
            )
            if x
        )
        return MediaProposal(
            amount=reading.amount,
            currency=reading.currency,
            description=caption or reading.merchant or "Compra (recibo)",
            date=reading.date,
            merchant=reading.merchant,
            source="photo",
            source_text=f"recibo (foto): {summary}",
            evidence=evidence,
            details=details,
        )

    async def _read_voice(self, evidence: Evidence, today: date) -> MediaProposal:
        assert self._transcriber is not None
        audio = await self._download(evidence)
        try:
            text = await self._transcriber.transcribe(audio, evidence.filename, evidence.mime_type)
        except TranscriptionError as exc:
            log.warning("transcription failed: %s", exc)
            raise MediaRejected(
                "No pude transcribir la nota de voz. Inténtalo de nuevo o escríbeme el gasto."
            ) from exc
        if not text:
            raise MediaRejected("No escuché nada en la nota de voz.")
        try:
            parsed = parse_expense(text, today=today, default_currency=self._default_currency)
        except ParseError as exc:
            raise MediaRejected(
                f"Escuché: «{text}», pero no pude entender el gasto ({exc}). "
                "Prueba diciendo algo como «almuerzo 25 soles»."
            ) from exc
        return MediaProposal(
            amount=parsed.amount,
            currency=parsed.currency,
            description=parsed.description,
            date=parsed.date,
            source="voice",
            source_text=f"nota de voz: «{text}»",
            evidence=evidence,
            details=[f"Escuché: «{text}»"],
        )
