"""How each budget is going: spent, remaining and where the current pace leads.

Pure functions over :class:`BudgetPlan` and ledger movements, in ``Decimal``.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal

from headless_et.agent.ledger_view import Movement
from headless_et.agent.primitives import money, pct
from headless_et.budgets.plans import BudgetPlan, same_name


def counts_against(m: Movement, plan: BudgetPlan) -> bool:
    if m.type != "withdrawal" or m.currency != plan.currency:
        return False
    if not plan.start <= m.date <= plan.end:
        return False
    if m.budget:
        return same_name(m.budget, plan.name)
    # By category only within the budget's group: «Supermercado (Familiar)» takes the familiar
    # accounts' «Supermercado» spending, and «Supermercado» the personal ones.
    if m.group is not None and m.group != plan.group:
        return False
    return same_name(m.category, plan.base_name)


@dataclass(frozen=True)
class BudgetStatus:
    plan: BudgetPlan
    spent: Decimal
    as_of: date
    projected: Decimal | None
    """Spending at the end of the period if the pace so far continues (None: period over)."""
    exhausted_on: date | None
    """Day the budget runs out at the current pace, if before the period ends."""

    @property
    def remaining(self) -> Decimal:
        return self.plan.amount - self.spent

    @property
    def used_ratio(self) -> Decimal:
        return self.spent / self.plan.amount if self.plan.amount else Decimal(0)

    @property
    def elapsed_days(self) -> int:
        return (min(self.as_of, self.plan.end) - self.plan.start).days + 1

    @property
    def total_days(self) -> int:
        return (self.plan.end - self.plan.start).days + 1

    def to_dict(self) -> dict[str, str | None]:
        cur = self.plan.currency
        out: dict[str, str | None] = {
            "budget": self.plan.name,
            "group": self.plan.group,
            "period": f"{self.plan.start.isoformat()} a {self.plan.end.isoformat()}",
            "amount": money(self.plan.amount, cur),
            "spent": money(self.spent, cur),
            "remaining": money(self.remaining, cur),
            "used_pct": pct(self.spent, self.plan.amount),
            "days_elapsed": f"{self.elapsed_days} de {self.total_days}",
        }
        if self.projected is not None:
            out["projected_at_period_end"] = money(self.projected, cur)
            out["projected_pct"] = pct(self.projected, self.plan.amount)
        if self.exhausted_on is not None:
            out["runs_out_on_at_current_pace"] = self.exhausted_on.isoformat()
        out["status"] = self.label
        return out

    @property
    def label(self) -> str:
        if self.spent > self.plan.amount:
            return "excedido"
        if self.spent == self.plan.amount:
            return "agotado"
        if self.exhausted_on is not None:
            return "en riesgo: al ritmo actual se agota antes de fin de periodo"
        return "en camino"


def compute_status(plan: BudgetPlan, movements: list[Movement], today: date) -> BudgetStatus:
    spent = sum((m.amount for m in movements if counts_against(m, plan)), Decimal(0))
    projected: Decimal | None = None
    exhausted_on: date | None = None
    if plan.start <= today < plan.end:
        elapsed = (today - plan.start).days + 1
        total = (plan.end - plan.start).days + 1
        projected = spent * total / elapsed
        if spent and spent < plan.amount < projected:
            daily = spent / elapsed
            days = math.ceil(plan.amount / daily)
            exhausted_on = plan.start + timedelta(days=days - 1)
    return BudgetStatus(plan, spent, today, projected, exhausted_on)


def statuses(plans: list[BudgetPlan], movements: list[Movement], today: date) -> list[BudgetStatus]:
    out = [compute_status(p, movements, today) for p in plans]
    return sorted(out, key=lambda s: s.used_ratio, reverse=True)
