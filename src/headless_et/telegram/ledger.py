"""What the Telegram flow needs from the ledger, on top of the shared Firefly client."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Protocol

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
from headless_et.telegram.models import Candidate, ExpenseDraft


class WriteOutcome(StrEnum):
    CREATED = "created"
    ENRICHED = "enriched"
    """It was already in the ledger (e.g. from a card email); the Telegram evidence was added."""
    UNCHANGED = "unchanged"
    AMBIGUOUS = "ambiguous"
    """Nothing written: the user must say whether it is one of ``candidates`` or a new one."""
    DUPLICATE = "duplicate"
    """Firefly refused it as an exact duplicate (same description, amount and date)."""


@dataclass(frozen=True)
class WriteResult:
    outcome: WriteOutcome
    tx_id: str | None = None
    candidates: list[Candidate] = field(default_factory=list)


class LedgerWriter(Protocol):
    async def record(self, draft: ExpenseDraft) -> WriteResult:
        """Create the expense, or enrich the existing copy, or report ambiguity."""
        ...

    async def record_as_new(self, draft: ExpenseDraft) -> WriteResult:
        """The user said it is a new movement: create it without matching."""
        ...

    async def record_into(self, draft: ExpenseDraft, candidate: Candidate) -> WriteResult:
        """The user said it is ``candidate``: add the Telegram evidence to it."""
        ...


def to_new_transaction(draft: ExpenseDraft, *, source_account_id: str | None) -> NewTransaction:
    # No merchant or destination: what the user types ("almuerzo", "taxi") is a description,
    # not an expense account. Firefly files it under "(no name)", which a later card email
    # can fill in through enrichment.
    return NewTransaction(
        type=TransactionType.WITHDRAWAL,
        date=draft.date,
        amount=draft.amount,
        description=draft.description,
        currency_code=draft.currency,
        source_id=source_account_id or None,
        tags=draft.tags,
        notes=f"Telegram: {draft.source_text}",
        external_id=draft.external_id,
    )


def _candidate(match: Match) -> Candidate:
    s = match.split
    return Candidate(
        group_id=match.group.id,
        journal_id=s.transaction_journal_id,
        label=(
            f"{s.date.strftime('%d/%m')} · {s.counterparty or s.description} · "
            f"{s.currency_code or ''} {s.amount:,.2f}"
        ).replace("  ", " "),
    )


def _result(result: Result) -> WriteResult:
    if result.outcome is Outcome.AMBIGUOUS:
        return WriteResult(
            WriteOutcome.AMBIGUOUS, candidates=[_candidate(m) for m in result.candidates[:3]]
        )
    assert result.group is not None
    return WriteResult(WriteOutcome(result.outcome.value), tx_id=result.group.id)


class FireflyLedgerWriter:
    """Adapter from the Telegram flow to :class:`headless_et.firefly.Ledger`."""

    def __init__(self, ledger: Ledger, *, source_account_id: str | None = None) -> None:
        self._ledger = ledger
        self._source_account_id = source_account_id

    def _tx(self, draft: ExpenseDraft) -> NewTransaction:
        return to_new_transaction(draft, source_account_id=self._source_account_id)

    async def record(self, draft: ExpenseDraft) -> WriteResult:
        tx = self._tx(draft)
        # Idempotency first: this exact Telegram message was already written.
        for group in await self._ledger.client.find_by_external_id(tx.external_id or ""):
            return WriteResult(WriteOutcome.UNCHANGED, tx_id=group.id)

        # Match without our external_id: the shared matcher treats two different external ids
        # as two different charges, which would hide the card-email copy of this same expense.
        matches = await self._ledger.find_matches(tx.model_copy(update={"external_id": None}))
        choice = self._ledger.choose(matches)
        try:
            if isinstance(choice, list):
                return _result(Result(Outcome.AMBIGUOUS, candidates=choice))
            if choice is None:
                return _result(await self._ledger.create(tx))
            return _result(await self._ledger.enrich(choice, tx))
        except FireflyDuplicateError:
            return WriteResult(WriteOutcome.DUPLICATE)

    async def record_as_new(self, draft: ExpenseDraft) -> WriteResult:
        try:
            return _result(await self._ledger.create(self._tx(draft)))
        except FireflyDuplicateError:
            return WriteResult(WriteOutcome.DUPLICATE)

    async def record_into(self, draft: ExpenseDraft, candidate: Candidate) -> WriteResult:
        group = await self._ledger.client.get_transaction(candidate.group_id)
        split = next(
            s for s in group.transactions if s.transaction_journal_id == candidate.journal_id
        )
        match = Match(group, split, MatchReason.HEURISTIC, score=1.0)
        return _result(await self._ledger.enrich(match, self._tx(draft)))
