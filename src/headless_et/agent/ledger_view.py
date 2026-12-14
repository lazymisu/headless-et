"""Read-only view of the ledger that the agent's tools compute on.

The tools never talk to Firefly directly: they get flat :class:`Movement` rows and account
balances from a :class:`LedgerView`. Firefly is the real one; tests and evals use an in-memory
one with the same shape.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Protocol

from headless_et.accounts import AccountDirectory
from headless_et.firefly import FireflyClient, TransactionType


@dataclass(frozen=True)
class Movement:
    id: str
    """Firefly transaction group id: the evidence behind every figure."""
    date: date
    type: str
    """``withdrawal`` (gasto), ``deposit`` (ingreso) or ``transfer``."""
    amount: Decimal
    """Always positive; ``type`` says the direction."""
    currency: str
    description: str
    counterparty: str | None = None
    category: str | None = None
    budget: str | None = None
    tags: tuple[str, ...] = ()
    account: str | None = None
    """Own account involved: source of a withdrawal, destination of a deposit."""
    account_id: str | None = None
    group: str | None = None
    """Group of that account («personal» / «familiar»), if known."""


@dataclass(frozen=True)
class Balance:
    account: str
    currency: str
    amount: Decimal
    group: str | None = None


@dataclass
class LedgerSnapshot:
    movements: list[Movement] = field(default_factory=list)
    balances: list[Balance] = field(default_factory=list)


class LedgerView(Protocol):
    async def movements(self, start: date, end: date) -> list[Movement]:
        """Every movement dated in ``[start, end]``, inclusive."""
        ...

    async def balances(self) -> list[Balance]:
        """Current balance of each active asset account that counts towards net worth."""
        ...


class InMemoryLedgerView:
    def __init__(self, snapshot: LedgerSnapshot) -> None:
        self._snapshot = snapshot

    async def movements(self, start: date, end: date) -> list[Movement]:
        return [m for m in self._snapshot.movements if start <= m.date <= end]

    async def balances(self) -> list[Balance]:
        return list(self._snapshot.balances)


class FireflyLedgerView:
    def __init__(
        self,
        client: FireflyClient,
        *,
        default_currency: str = "PEN",
        directory: AccountDirectory | None = None,
    ) -> None:
        self._client = client
        self._default_currency = default_currency
        self._directory = directory

    async def _groups(self) -> dict[str, str]:
        if self._directory is None:
            return {}
        return {a.id: a.group for a in await self._directory.accounts()}

    async def movements(self, start: date, end: date) -> list[Movement]:
        groups = await self._groups()
        out: list[Movement] = []
        async for group in self._client.iter_transactions(start, end):
            for s in group.transactions:
                day = s.date.date()
                if not start <= day <= end:
                    continue
                deposit = s.type is TransactionType.DEPOSIT
                own = s.destination_name if deposit else s.source_name
                own_id = s.destination_id if deposit else s.source_id
                out.append(
                    Movement(
                        id=group.id,
                        date=day,
                        type=s.type.value,
                        amount=abs(s.amount),
                        currency=s.currency_code or self._default_currency,
                        description=s.description,
                        counterparty=s.counterparty,
                        category=s.category_name,
                        budget=s.budget_name,
                        tags=tuple(s.tags),
                        account=own,
                        account_id=own_id,
                        group=groups.get(own_id or "") if groups else None,
                    )
                )
        return out

    async def balances(self) -> list[Balance]:
        groups = await self._groups()
        return [
            Balance(
                account=a.name,
                currency=a.currency_code or self._default_currency,
                amount=a.current_balance,
                group=groups.get(a.id) if groups else None,
            )
            for a in await self._client.list_accounts("asset")
            if a.active and a.include_net_worth
        ]
