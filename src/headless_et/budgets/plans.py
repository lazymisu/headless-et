"""Monthly budgets: where their amounts come from (Firefly) and how they are set.

A budget is matched to spending by name: a withdrawal counts against it when Firefly has it
assigned to that budget, or when it has no budget and its category has the same name. The
auto-categorizer assigns both, so «Restaurantes» the category feeds «Restaurantes» the budget.
"""

from __future__ import annotations

import asyncio
import calendar
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from enum import StrEnum
from typing import Protocol

from headless_et.accounts.groups import Group, split_budget_name
from headless_et.agent.primitives import _fold
from headless_et.firefly import Budget, BudgetLimit, FireflyClient


def month_bounds(day: date) -> tuple[date, date]:
    return day.replace(day=1), day.replace(day=calendar.monthrange(day.year, day.month)[1])


def same_name(a: str | None, b: str | None) -> bool:
    return bool(a) and bool(b) and _fold(a) == _fold(b)


@dataclass(frozen=True)
class BudgetPlan:
    """How much a budget allows for one period."""

    budget_id: str
    name: str
    amount: Decimal
    currency: str
    start: date
    end: date

    @property
    def group(self) -> Group:
        """«Supermercado (Familiar)» is a familiar budget; a name without suffix is personal."""
        return split_budget_name(self.name)[1]

    @property
    def base_name(self) -> str:
        """The name without the group suffix: the category whose spending it covers."""
        return split_budget_name(self.name)[0]


class BudgetSource(Protocol):
    async def plans(self, start: date, end: date) -> list[BudgetPlan]:
        """Budgets with an amount for a period that overlaps ``[start, end]``."""
        ...

    async def names(self) -> list[str]:
        """Names of the active budgets (with or without an amount)."""
        ...


class SetOutcome(StrEnum):
    CREATED = "created"
    UPDATED = "updated"


@dataclass(frozen=True)
class SetResult:
    outcome: SetOutcome
    budget_id: str
    name: str


class BudgetWriter(Protocol):
    async def set_monthly(
        self, name: str, amount: Decimal, currency: str, today: date
    ) -> SetResult: ...


class BudgetStore(BudgetSource, BudgetWriter, Protocol):
    """Reads and writes budgets (what the Telegram flow needs)."""


class InMemoryBudgets:
    """Budgets for tests and evals. Also a :class:`BudgetWriter`."""

    def __init__(self, plans: list[BudgetPlan] | None = None) -> None:
        self._plans = list(plans or [])

    async def plans(self, start: date, end: date) -> list[BudgetPlan]:
        return [p for p in self._plans if p.start <= end and p.end >= start]

    async def names(self) -> list[str]:
        return sorted({p.name for p in self._plans})

    async def set_monthly(
        self, name: str, amount: Decimal, currency: str, today: date
    ) -> SetResult:
        start, end = month_bounds(today)
        for i, p in enumerate(self._plans):
            if same_name(p.name, name):
                self._plans[i] = BudgetPlan(p.budget_id, p.name, amount, currency, start, end)
                return SetResult(SetOutcome.UPDATED, p.budget_id, p.name)
        budget_id = str(len(self._plans) + 1)
        self._plans.append(BudgetPlan(budget_id, name, amount, currency, start, end))
        return SetResult(SetOutcome.CREATED, budget_id, name)


def _plan_from_limit(budget: Budget, limit: BudgetLimit, default_currency: str) -> BudgetPlan:
    return BudgetPlan(
        budget_id=budget.id,
        name=budget.name,
        amount=limit.amount,
        currency=limit.currency_code or budget.currency_code or default_currency,
        start=limit.start.date(),
        end=limit.end.date(),
    )


class FireflyBudgets:
    """Reads budget amounts from Firefly's budget limits, and sets monthly auto-budgets."""

    def __init__(self, client: FireflyClient, *, default_currency: str = "PEN") -> None:
        self._client = client
        self._currency = default_currency

    async def _active(self) -> list[Budget]:
        return [b for b in await self._client.list_budgets() if b.active]

    async def names(self) -> list[str]:
        return [b.name for b in await self._active()]

    async def plans(self, start: date, end: date) -> list[BudgetPlan]:
        budgets = await self._active()
        limits = await asyncio.gather(
            *(self._client.list_budget_limits(b.id, start, end) for b in budgets)
        )
        out: list[BudgetPlan] = []
        for budget, budget_limits in zip(budgets, limits, strict=True):
            overlapping = [
                lim for lim in budget_limits if lim.start.date() <= end and lim.end.date() >= start
            ]
            if overlapping:
                out += [_plan_from_limit(budget, lim, self._currency) for lim in overlapping]
            elif (
                budget.auto_budget_amount
                and budget.auto_budget_period == "monthly"
                and budget.auto_budget_type not in (None, "none")
            ):
                # Firefly creates the month's limit from its cron; until then use the auto amount.
                m_start, m_end = month_bounds(start)
                out.append(
                    BudgetPlan(
                        budget.id,
                        budget.name,
                        budget.auto_budget_amount,
                        budget.currency_code or self._currency,
                        m_start,
                        m_end,
                    )
                )
        return out

    async def set_monthly(
        self, name: str, amount: Decimal, currency: str, today: date
    ) -> SetResult:
        """Make ``name`` a monthly budget of ``amount`` from this month on.

        Creates or updates a Firefly auto-budget (``reset`` each month) and upserts the limit
        of the current month, so the new amount applies right away.
        """
        amount_text = format(amount, "f")
        auto = {
            "auto_budget_type": "reset",
            "auto_budget_amount": amount_text,
            "auto_budget_period": "monthly",
            "auto_budget_currency_code": currency,
        }
        existing = next(
            (b for b in await self._client.list_budgets() if same_name(b.name, name)), None
        )
        if existing is None:
            budget = await self._client.create_budget({"name": name, "active": True, **auto})
            outcome = SetOutcome.CREATED
        else:
            budget = await self._client.update_budget(existing.id, {"active": True, **auto})
            outcome = SetOutcome.UPDATED

        start, end = month_bounds(today)
        limits = await self._client.list_budget_limits(budget.id, start, end)
        this_month = next(
            (
                lim
                for lim in limits
                if lim.start.date() == start
                and lim.end.date() == end
                and (lim.currency_code or currency) == currency
            ),
            None,
        )
        if this_month is None:
            await self._client.create_budget_limit(budget.id, start, end, amount_text, currency)
        else:
            await self._client.update_budget_limit(budget.id, this_month.id, amount_text)
        return SetResult(outcome, budget.id, budget.name)
