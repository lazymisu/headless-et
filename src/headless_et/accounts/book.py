"""Asset accounts by group, and the recurring transactions that feed them.

:class:`FireflyAccountBook` reads and writes Firefly. :class:`InMemoryAccountBook` has the same
shape for tests and evals. Both answer which group an account is in and which account a group
uses by default, which is what the Telegram flow, the agent and the ledger view need.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal
from typing import Any, Protocol

from headless_et.accounts.groups import (
    DEFAULT_GROUP,
    GROUPS,
    Group,
    budget_name,
    group_from_notes,
    notes_for,
)
from headless_et.accounts.specs import (
    AccountChange,
    AccountGroupChange,
    NewAccount,
    NewRecurring,
    RecurringChange,
)
from headless_et.firefly import Account, FireflyClient, Recurrence, TransactionType

_ROLES = {
    "banco": "defaultAsset",
    "ahorro": "savingAsset",
    "efectivo": "cashWalletAsset",
    "tarjeta_credito": "ccAsset",
}


@dataclass(frozen=True)
class GroupAccount:
    id: str
    name: str
    group: Group
    currency: str
    balance: Decimal
    role: str | None = None
    main: bool = False
    include_net_worth: bool = True

    @property
    def is_credit_card(self) -> bool:
        return self.role == "ccAsset"


@dataclass(frozen=True)
class RecurringInfo:
    id: str
    kind: str
    """``expense``, ``income`` or ``transfer``."""
    title: str
    amount: Decimal
    currency: str
    active: bool
    account_id: str | None
    account_name: str | None
    group: Group | None
    counterparty: str | None = None
    category: str | None = None
    schedule: str = ""
    next_date: date | None = None
    transaction_id: str | None = None


class AccountDirectory(Protocol):
    """Read side: which accounts exist and which group each one is in."""

    async def accounts(self) -> list[GroupAccount]: ...

    async def default_account(self, group: Group) -> GroupAccount | None: ...

    async def groups_in_use(self) -> list[Group]: ...


class AccountBook(AccountDirectory, Protocol):
    async def recurrences(self) -> list[RecurringInfo]: ...

    async def create_account(self, spec: NewAccount) -> str: ...

    async def set_account_group(self, spec: AccountGroupChange) -> str: ...

    async def transaction_count(self, account_id: str) -> int: ...

    async def change_account(self, spec: AccountChange) -> str: ...

    async def create_recurring(self, spec: NewRecurring) -> str: ...

    async def change_recurring(self, spec: RecurringChange) -> str: ...


def pick_default(
    accounts: list[GroupAccount], group: Group, preferred_id: str | None = None
) -> GroupAccount | None:
    """The account marked ``principal``; else ``preferred_id``; else the first non-card one."""
    mine = [a for a in accounts if a.group == group]
    if not mine:
        return None
    for a in mine:
        if a.main:
            return a
    for a in mine:
        if preferred_id and a.id == preferred_id:
            return a
    plain = [a for a in mine if not a.is_credit_card]
    return sorted(plain or mine, key=lambda a: (len(a.id), a.id))[0]


class _DirectoryMixin:
    _preferred_id: str | None = None

    async def accounts(self) -> list[GroupAccount]:  # pragma: no cover - overridden
        raise NotImplementedError

    async def default_account(self, group: Group) -> GroupAccount | None:
        return pick_default(await self.accounts(), group, self._preferred_id)

    async def groups_in_use(self) -> list[Group]:
        present = {a.group for a in await self.accounts()}
        return [g for g in GROUPS if g in present] or [DEFAULT_GROUP]


def _group_account(a: Account, default_currency: str) -> GroupAccount:
    group, main = group_from_notes(a.notes)
    return GroupAccount(
        id=a.id,
        name=a.name,
        group=group,
        currency=a.currency_code or default_currency,
        balance=a.current_balance,
        role=a.account_role,
        main=main,
        include_net_worth=a.include_net_worth,
    )


def _schedule(r: Recurrence) -> str:
    if not r.repetitions:
        return ""
    rep = r.repetitions[0]
    match rep.type:
        case "monthly":
            return f"mensual, día {rep.moment}"
        case "weekly":
            days = ["lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo"]
            try:
                return f"semanal, los {days[int(rep.moment) - 1]}"
            except (ValueError, IndexError):
                return "semanal"
        case "yearly":
            return f"anual, el {rep.moment[5:]}" if len(rep.moment) >= 10 else "anual"
        case "daily":
            return "diario"
    return rep.type


def recurring_info(
    r: Recurrence, groups: dict[str, Group], default_currency: str
) -> RecurringInfo | None:
    tx = r.first
    if tx is None:
        return None
    kind = {"withdrawal": "expense", "deposit": "income"}.get(r.type.value, "transfer")
    if r.type is TransactionType.DEPOSIT:
        own_id, own_name, other = tx.destination_id, tx.destination_name, tx.source_name
    else:
        own_id, own_name, other = tx.source_id, tx.source_name, tx.destination_name
    return RecurringInfo(
        id=r.id,
        kind=kind,
        title=r.title,
        amount=abs(tx.amount),
        currency=tx.currency_code or default_currency,
        active=r.active,
        account_id=own_id,
        account_name=own_name,
        group=groups.get(own_id or ""),
        counterparty=other,
        category=tx.category_name,
        schedule=_schedule(r),
        next_date=r.next_date,
        transaction_id=tx.id,
    )


def _replace_group_line(notes: str | None, group: Group, main: bool) -> str:
    kept = [
        line for line in (notes or "").splitlines() if not line.strip().lower().startswith("grupo")
    ]
    return notes_for(group, main=main, extra="\n".join(kept).strip() or None)


class FireflyAccountBook(_DirectoryMixin):
    def __init__(
        self,
        client: FireflyClient,
        *,
        default_currency: str = "PEN",
        preferred_account_id: str | None = None,
        today: Callable[[], date] = date.today,
        cache_seconds: float = 120,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._client = client
        self._currency = default_currency
        self._preferred_id = preferred_account_id or None
        self._today = today
        self._cache_seconds = cache_seconds
        self._clock = clock
        self._cached: list[GroupAccount] | None = None
        self._loaded_at = float("-inf")

    def _invalidate(self) -> None:
        self._cached = None

    async def accounts(self) -> list[GroupAccount]:
        if self._cached is None or self._clock() - self._loaded_at > self._cache_seconds:
            raw = await self._client.list_accounts("asset")
            self._cached = [_group_account(a, self._currency) for a in raw if a.active]
            self._loaded_at = self._clock()
        return list(self._cached)

    async def recurrences(self) -> list[RecurringInfo]:
        groups = {a.id: a.group for a in await self.accounts()}
        out = []
        for r in await self._client.list_recurrences():
            info = recurring_info(r, groups, self._currency)
            if info is not None:
                out.append(info)
        return out

    async def create_account(self, spec: NewAccount) -> str:
        payload: dict[str, Any] = {
            "name": spec.name,
            "type": "asset",
            "account_role": _ROLES[spec.kind],
            "currency_code": spec.currency,
            "notes": notes_for(spec.group, main=spec.main),
            "include_net_worth": True,
            "active": True,
        }
        if spec.kind == "banco" and spec.group == "familiar":
            payload["account_role"] = "sharedAsset"
        if spec.opening_balance is not None:
            payload["opening_balance"] = format(spec.opening_balance, "f")
            payload["opening_balance_date"] = self._today().isoformat()
        if spec.kind == "tarjeta_credito":
            today = self._today()
            payload["credit_card_type"] = "monthlyFull"
            day = spec.payment_day or 1
            # Firefly only uses the day of this date; January has all 31.
            payload["monthly_payment_date"] = date(today.year, 1, day).isoformat()
        if spec.main:
            await self._clear_main(spec.group)
        account = await self._client.create_account(payload)
        self._invalidate()
        return account.id

    async def _clear_main(self, group: Group) -> None:
        """Only one ``principal`` per group: drop the mark from the current one."""
        raw = {a.id: a for a in await self._client.list_accounts("asset")}
        for acc in await self.accounts():
            if acc.group == group and acc.main and acc.id in raw:
                notes = _replace_group_line(raw[acc.id].notes, group, False)
                await self._client.update_account(acc.id, {"notes": notes})

    async def set_account_group(self, spec: AccountGroupChange) -> str:
        if spec.main:
            await self._clear_main(spec.group)
        raw = {a.id: a for a in await self._client.list_accounts("asset")}
        current = raw.get(spec.account_id)
        notes = _replace_group_line(current.notes if current else None, spec.group, spec.main)
        await self._client.update_account(spec.account_id, {"notes": notes})
        self._invalidate()
        return spec.account_id

    async def transaction_count(self, account_id: str) -> int:
        return await self._client.count_account_transactions(account_id)

    async def change_account(self, spec: AccountChange) -> str:
        match spec.action:
            case "rename":
                assert spec.new_name
                await self._client.update_account(spec.account_id, {"name": spec.new_name})
            case "archive":
                await self._client.update_account(spec.account_id, {"active": False})
            case "delete":
                await self._client.delete_account(spec.account_id)
        self._invalidate()
        return spec.account_id

    async def create_recurring(self, spec: NewRecurring) -> str:
        other_name = spec.counterparty or spec.description
        if spec.kind == "expense":
            other = await self._client.find_or_create_account(other_name, "expense")
            source_id, destination_id, tx_type = spec.account_id, other.id, "withdrawal"
        else:
            other = await self._client.find_or_create_account(other_name, "revenue")
            source_id, destination_id, tx_type = other.id, spec.account_id, "deposit"
        tx: dict[str, Any] = {
            "description": spec.description,
            "amount": format(spec.amount, "f"),
            "currency_code": spec.currency,
            "source_id": source_id,
            "destination_id": destination_id,
        }
        if spec.category:
            tx["category_id"] = (await self._client.find_or_create_category(spec.category)).id
            if spec.kind == "expense":
                wanted = budget_name(spec.category, spec.group).casefold()
                for b in await self._client.list_budgets():
                    if b.active and b.name.casefold() == wanted:
                        tx["budget_id"] = b.id
                        break
        payload = {
            "type": tx_type,
            "title": spec.description,
            "first_date": spec.first_date.isoformat(),
            "repeat_until": None,
            "apply_rules": True,
            "active": True,
            "notes": "Creado desde Telegram",
            "repetitions": [{"type": "monthly", "moment": str(spec.day), "skip": 0, "weekend": 1}],
            "transactions": [tx],
        }
        return (await self._client.create_recurrence(payload)).id

    async def _current_tx(self, recurring_id: str) -> dict[str, Any]:
        """The recurrence's transaction, by id, to send along with any update."""
        current = await self._client.get_recurrence(recurring_id)
        if current.first is None or not current.first.id:
            return {}
        return {"id": current.first.id}

    async def change_recurring(self, spec: RecurringChange) -> str:
        match spec.action:
            case "delete":
                await self._client.delete_recurrence(spec.recurring_id)
            case "pause" | "resume":
                # Firefly 6.7 answers 422 («at least one transaction») to an update without
                # transactions, so the current one goes along unchanged.
                await self._client.update_recurrence(
                    spec.recurring_id,
                    {
                        "active": spec.action == "resume",
                        "transactions": [await self._current_tx(spec.recurring_id)],
                    },
                )
            case "set_amount":
                assert spec.amount is not None
                tx = await self._current_tx(spec.recurring_id)
                tx["amount"] = format(spec.amount, "f")
                await self._client.update_recurrence(spec.recurring_id, {"transactions": [tx]})
        return spec.recurring_id


class InMemoryAccountBook(_DirectoryMixin):
    """Accounts and recurrences in memory, for tests and evals."""

    def __init__(
        self,
        accounts: list[GroupAccount] | None = None,
        recurrences: list[RecurringInfo] | None = None,
        *,
        preferred_account_id: str | None = None,
        transaction_counts: dict[str, int] | None = None,
    ) -> None:
        self._accounts = list(accounts or [])
        self._counts = dict(transaction_counts or {})
        self._recurrences = list(recurrences or [])
        self._preferred_id = preferred_account_id
        self._next = 100

    def _id(self) -> str:
        self._next += 1
        return str(self._next)

    async def accounts(self) -> list[GroupAccount]:
        return list(self._accounts)

    async def recurrences(self) -> list[RecurringInfo]:
        return list(self._recurrences)

    async def create_account(self, spec: NewAccount) -> str:
        if spec.main:
            self._accounts = [
                replace(a, main=False) if a.group == spec.group else a for a in self._accounts
            ]
        new = GroupAccount(
            id=self._id(),
            name=spec.name,
            group=spec.group,
            currency=spec.currency,
            balance=spec.opening_balance or Decimal(0),
            role=_ROLES[spec.kind],
            main=spec.main,
        )
        self._accounts.append(new)
        return new.id

    async def set_account_group(self, spec: AccountGroupChange) -> str:
        self._accounts = [
            replace(a, group=spec.group, main=spec.main) if a.id == spec.account_id else a
            for a in self._accounts
        ]
        return spec.account_id

    async def transaction_count(self, account_id: str) -> int:
        return self._counts.get(account_id, 0)

    async def change_account(self, spec: AccountChange) -> str:
        if spec.action == "rename":
            assert spec.new_name
            self._accounts = [
                replace(a, name=spec.new_name) if a.id == spec.account_id else a
                for a in self._accounts
            ]
        else:  # archived accounts are hidden, like inactive ones in Firefly
            self._accounts = [a for a in self._accounts if a.id != spec.account_id]
        return spec.account_id

    async def create_recurring(self, spec: NewRecurring) -> str:
        info = RecurringInfo(
            id=self._id(),
            kind=spec.kind,
            title=spec.description,
            amount=spec.amount,
            currency=spec.currency,
            active=True,
            account_id=spec.account_id,
            account_name=spec.account_name,
            group=spec.group,
            counterparty=spec.counterparty,
            category=spec.category,
            schedule=f"mensual, día {spec.day}",
            next_date=spec.first_date,
        )
        self._recurrences.append(info)
        return info.id

    async def change_recurring(self, spec: RecurringChange) -> str:
        out = []
        for r in self._recurrences:
            if r.id != spec.recurring_id:
                out.append(r)
            elif spec.action == "delete":
                continue
            elif spec.action == "set_amount":
                assert spec.amount is not None
                out.append(replace(r, amount=spec.amount))
            else:
                out.append(replace(r, active=spec.action == "resume"))
        self._recurrences = out
        return spec.recurring_id
