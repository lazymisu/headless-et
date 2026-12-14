"""Which group (and account) a new expense goes to.

In order: what the person said («… familiar»), the only group in use, then history: the account
the person used for the same merchant or description in the last months, if those expenses all
(or nearly all) went to one group. When nothing decides it, the bot asks with buttons.
"""

from __future__ import annotations

import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Literal, Protocol

from headless_et.accounts.book import AccountDirectory, GroupAccount
from headless_et.accounts.groups import DEFAULT_GROUP, Group
from headless_et.firefly import normalize_merchant

if TYPE_CHECKING:
    from headless_et.agent.ledger_view import Movement

Reason = Literal["explicit", "only_group", "history", "fallback"]


class _MovementSource(Protocol):
    async def movements(self, start: date, end: date) -> list[Movement]: ...


@dataclass(frozen=True)
class GroupGuess:
    group: Group
    account_id: str | None
    account_name: str | None
    reason: Reason
    note: str | None = None
    """Shown in the draft, e.g. why the group differs from what the person asked."""


def _key(text: str | None) -> str:
    key = normalize_merchant(text or "") if text else ""
    return "" if key in {"no name", "(no name)"} else key


class GroupGuesser:
    def __init__(
        self,
        directory: AccountDirectory,
        view: _MovementSource | None = None,
        *,
        history_days: int = 180,
        min_share: Decimal = Decimal("0.8"),
        cache_seconds: float = 1800,
        today: Callable[[], date] = date.today,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._directory = directory
        self._view = view
        self._history_days = history_days
        self._min_share = min_share
        self._cache_seconds = cache_seconds
        self._today = today
        self._clock = clock
        self._history: dict[str, Counter[str]] | None = None
        self._loaded_at = float("-inf")

    @property
    def directory(self) -> AccountDirectory:
        return self._directory

    async def groups_in_use(self) -> list[Group]:
        return await self._directory.groups_in_use()

    async def _load_history(self) -> dict[str, Counter[str]]:
        if self._history is not None and self._clock() - self._loaded_at < self._cache_seconds:
            return self._history
        history: dict[str, Counter[str]] = {}
        if self._view is not None:
            today = self._today()
            for m in await self._view.movements(today - timedelta(days=self._history_days), today):
                if m.type != "withdrawal" or not m.account_id:
                    continue
                for key in {_key(m.counterparty), _key(m.description)}:
                    if key:
                        history.setdefault(key, Counter())[m.account_id] += 1
        self._history, self._loaded_at = history, self._clock()
        return history

    def _guess(self, g: Group, account: GroupAccount | None, reason: Reason) -> GroupGuess:
        if account is None:
            return GroupGuess(g, None, None, reason)
        return GroupGuess(g, account.id, account.name, reason)

    async def for_group(self, group: Group) -> GroupGuess:
        """The group's default account; personal if the group has no accounts yet."""
        account = await self._directory.default_account(group)
        if account is not None:
            return self._guess(group, account, "explicit")
        fallback = await self._directory.default_account(DEFAULT_GROUP)
        return GroupGuess(
            DEFAULT_GROUP,
            fallback.id if fallback else None,
            fallback.name if fallback else None,
            "fallback",
            note=(
                f"⚠️ Aún no tienes cuentas en el grupo {group}; lo dejé en personal. "
                "Pídeme crear una cuenta para ese grupo."
            ),
        )

    async def guess(
        self, description: str, merchant: str | None, explicit: Group | None = None
    ) -> GroupGuess | None:
        """The group to suggest, or None if the person should choose."""
        if explicit is not None:
            return await self.for_group(explicit)
        groups = await self._directory.groups_in_use()
        if len(groups) == 1:
            account = await self._directory.default_account(groups[0])
            return self._guess(groups[0], account, "only_group")
        try:
            history = await self._load_history()
        except Exception:
            history = {}
        accounts = {a.id: a for a in await self._directory.accounts()}
        for key in (_key(merchant), _key(description)):
            counts = history.get(key) if key else None
            if not counts:
                continue
            by_group: Counter[str] = Counter()
            for account_id, n in counts.items():
                if account_id in accounts:
                    by_group[accounts[account_id].group] += n
            if not by_group:
                continue
            group, hits = by_group.most_common(1)[0]
            if Decimal(hits) / Decimal(sum(by_group.values())) < self._min_share:
                return None
            account_id = next(
                a for a, _ in counts.most_common() if a in accounts and accounts[a].group == group
            )
            return self._guess(accounts[account_id].group, accounts[account_id], "history")
        return None
