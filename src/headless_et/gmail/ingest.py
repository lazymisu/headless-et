"""From a card email to a Firefly transaction, through create-or-enrich.

Order of readers: the first template whose sender matches; if it raises
:class:`TemplateMismatch` (a movement it cannot read) or no template knows the sender, the
Claude fallback, whose answer is verified against the email text. Emails a template recognises
as non-movements (promotions, statements) are ignored without calling Claude.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any
from urllib.parse import quote
from zoneinfo import ZoneInfo

from headless_et.firefly import (
    FireflyDuplicateError,
    Ledger,
    Match,
    MatchReason,
    NewTransaction,
    Outcome,
    Result,
    TransactionType,
)

from .extractor import ExtractionRejected, Extractor, verify
from .models import CardCharge, ChargeKind, EmailMessage
from .settings import parse_card_accounts
from .templates import DEFAULT_TEMPLATES, BankTemplate, TemplateMismatch

log = logging.getLogger(__name__)


class Status(StrEnum):
    CREATED = "created"
    ENRICHED = "enriched"
    """The movement was already in the ledger (e.g. from Telegram); the email was added to it."""
    UNCHANGED = "unchanged"
    NEEDS_REVIEW = "needs_review"
    """Nothing written: ambiguous match or unreadable email. Queued for the user."""
    IGNORED = "ignored"
    """Not a card purchase or refund (promotion, statement, payment...)."""


@dataclass
class IngestResult:
    gmail_id: str
    status: Status
    detail: str = ""
    tx_id: str | None = None
    charge: CardCharge | None = None
    candidates: list[dict[str, Any]] = field(default_factory=list)

    def record(self) -> dict[str, Any]:
        return {"status": self.status.value, "detail": self.detail, "tx_id": self.tx_id}


class CardAccounts:
    """Which Firefly asset account a card's movements belong to."""

    def __init__(self, mapping: dict[str, str], default: str | None = None) -> None:
        self._mapping = {k.upper(): v for k, v in mapping.items()}
        self._default = default or None

    @classmethod
    def parse(cls, raw: str, default: str | None = None) -> CardAccounts:
        return cls(parse_card_accounts(raw), default)

    def account_for(self, last4: str | None, currency: str) -> str | None:
        if last4:
            for key in (f"{last4}/{currency}".upper(), last4):
                if key in self._mapping:
                    return self._mapping[key]
        return self._default


def gmail_url(email: EmailMessage) -> str:
    if email.message_id:
        return f"https://mail.google.com/mail/u/0/#search/rfc822msgid%3A{quote(email.message_id)}"
    return f"https://mail.google.com/mail/u/0/#all/{email.gmail_id}"


def to_transaction(
    charge: CardCharge, email: EmailMessage, accounts: CardAccounts
) -> NewTransaction:
    account = accounts.account_for(charge.card_last4, charge.currency)
    is_refund = charge.kind is ChargeKind.REFUND
    description = charge.merchant or (
        f"Devolución tarjeta {charge.bank}" if is_refund else f"Consumo tarjeta {charge.bank}"
    )
    tags = ["gmail", charge.bank.split(".")[0]]
    if charge.card_last4:
        tags.append(f"tarjeta-{charge.card_last4}")
    if charge.extractor == "claude":
        tags.append("gmail-ia")
    lines = [
        f"Correo {charge.bank}: «{email.subject}» ({email.received_at.isoformat()}).",
        f"Monto en el correo: «{charge.amount_text}». Lector: {charge.extractor}.",
    ]
    if charge.operation_id:
        lines.append(f"Operación: {charge.operation_id}.")
    lines += [f"Aviso: {w}." for w in charge.warnings]
    return NewTransaction(
        type=TransactionType.DEPOSIT if is_refund else TransactionType.WITHDRAWAL,
        date=charge.occurred_at,
        amount=charge.amount,
        description=description,
        merchant=charge.merchant,
        currency_code=charge.currency,
        source_id=None if is_refund else account,
        destination_id=account if is_refund else None,
        tags=tags,
        notes="\n".join(lines),
        external_id=f"gmail:{email.gmail_id}",
        external_url=gmail_url(email),
    )


class CardEmailIngestor:
    def __init__(
        self,
        ledger: Ledger,
        *,
        accounts: CardAccounts,
        tz: ZoneInfo,
        templates: Sequence[BankTemplate] = DEFAULT_TEMPLATES,
        extractor: Extractor | None = None,
        attach_email: bool = True,
    ) -> None:
        self.ledger = ledger
        self.accounts = accounts
        self.tz = tz
        self.templates = templates
        self.extractor = extractor
        self.attach_email = attach_email

    async def read(self, email: EmailMessage) -> CardCharge | None:
        """Read the movement, or ``None`` if the email is not one.

        Raises :class:`ExtractionRejected` when it may be a movement but cannot be read safely.
        """
        for template in self.templates:
            if not template.matches(email):
                continue
            try:
                return template.parse(email, self.tz)
            except TemplateMismatch as exc:
                log.info("gmail %s: %s; trying Claude", email.gmail_id, exc)
                break
        if self.extractor is None:
            raise ExtractionRejected("formato desconocido y la extracción con IA está desactivada")
        raw = await self.extractor.extract(email)
        if raw is None:
            return None
        return verify(raw, email, self.tz)

    async def ingest(self, email: EmailMessage) -> IngestResult:
        """Create the movement, or enrich the copy already in the ledger, or ask the user."""
        return await self._write(email, mode="auto")

    async def ingest_into(self, email: EmailMessage, group_id: str) -> IngestResult:
        """The user said the email is the movement ``group_id``: add the evidence to it."""
        return await self._write(email, mode="into", group_id=group_id)

    async def ingest_as_new(self, email: EmailMessage) -> IngestResult:
        """The user said the email is a new movement: create it without matching."""
        return await self._write(email, mode="new")

    async def _write(
        self, email: EmailMessage, *, mode: str, group_id: str | None = None
    ) -> IngestResult:
        try:
            charge = await self.read(email)
        except ExtractionRejected as exc:
            return IngestResult(email.gmail_id, Status.NEEDS_REVIEW, f"no se pudo leer: {exc}")
        if charge is None:
            return IngestResult(email.gmail_id, Status.IGNORED, "no es un consumo ni devolución")

        tx = to_transaction(charge, email, self.accounts)
        try:
            if mode == "new":
                result = await self.ledger.create(tx)
            elif mode == "into" and group_id is not None:
                group = await self.ledger.client.get_transaction(group_id)
                match = Match(group, group.first, MatchReason.HEURISTIC, score=1.0)
                result = await self.ledger.enrich(match, tx)
            else:
                result = await self.ledger.create_or_enrich(tx)
        except FireflyDuplicateError:
            # Firefly's duplicate hash covers the whole payload, external_id included.
            return IngestResult(email.gmail_id, Status.UNCHANGED, "ya registrado", charge=charge)

        if result.outcome is Outcome.AMBIGUOUS:
            candidates = [
                {
                    "group_id": m.group.id,
                    "journal_id": m.split.transaction_journal_id,
                    "date": m.split.date.date().isoformat(),
                    "description": m.split.counterparty or m.split.description,
                    "amount": format(m.split.amount, "f"),
                    "currency": m.split.currency_code,
                }
                for m in result.candidates[:3]
            ]
            return IngestResult(
                email.gmail_id,
                Status.NEEDS_REVIEW,
                "varios movimientos parecidos; el usuario debe elegir",
                charge=charge,
                candidates=candidates,
            )

        return await self._finish(email, charge, result)

    async def _finish(
        self, email: EmailMessage, charge: CardCharge, result: Result
    ) -> IngestResult:
        assert result.group is not None
        if result.outcome is Outcome.CREATED:
            journal_id = result.group.first.transaction_journal_id
        else:
            assert result.match is not None
            journal_id = result.match.split.transaction_journal_id
        if self.attach_email and result.outcome in (Outcome.CREATED, Outcome.ENRICHED):
            await self._attach(journal_id, email)
        return IngestResult(
            email.gmail_id, Status(result.outcome.value), tx_id=result.group.id, charge=charge
        )

    async def _attach(self, journal_id: str, email: EmailMessage) -> None:
        if not email.raw:
            return
        try:
            await self.ledger.client.upload_attachment(
                journal_id,
                f"gmail-{email.gmail_id}.eml",
                email.raw,
                title=email.subject or "Correo de la tarjeta",
                notes=f"Correo de {email.sender} recibido el {email.received_at.isoformat()}",
            )
        except Exception:
            # The transaction and its external_id/notes already carry the evidence.
            log.exception("gmail %s: could not attach the email", email.gmail_id)
