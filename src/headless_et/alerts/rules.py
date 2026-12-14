"""Alert rules: pure functions from ledger data to the alerts worth sending.

Every figure in an alert is computed here, in ``Decimal``; no LLM is involved. Each alert has a
stable ``key`` so the engine sends it once.
"""

from __future__ import annotations

import calendar
import statistics
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal
from enum import IntEnum

from headless_et.agent.ledger_view import Movement
from headless_et.agent.primitives import money, pct
from headless_et.budgets.status import BudgetStatus
from headless_et.firefly import (
    Account,
    Bill,
    Recurrence,
    TransactionType,
    normalize_merchant,
)

_WEEKDAYS = ["lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo"]


class Priority(IntEnum):
    DUE = 0
    ANOMALY = 1
    BUDGET = 2


@dataclass(frozen=True)
class Alert:
    key: str
    """Stable id: the same situation always gives the same key, so it is sent once."""
    priority: Priority
    text: str


def when(day: date, today: date) -> str:
    delta = (day - today).days
    if delta == 0:
        return "hoy"
    if delta == 1:
        return "mañana"
    return f"el {_WEEKDAYS[day.weekday()]} {day.strftime('%d/%m')}"


# --------------------------------------------------------------------------- budgets


@dataclass(frozen=True)
class BudgetRules:
    thresholds: tuple[int, ...] = (80, 100)
    """Percentages of the budget that trigger an alert (the highest crossed one is sent)."""
    pace_min_days: int = 7
    """Warn about the pace only after this many days of the period, when it's meaningful."""


def budget_alerts(
    statuses: Iterable[BudgetStatus], today: date, rules: BudgetRules | None = None
) -> list[Alert]:
    rules = rules or BudgetRules()
    out: list[Alert] = []
    for st in statuses:
        plan = st.plan
        if not plan.start <= today <= plan.end or plan.amount <= 0:
            continue
        used = st.spent * 100 / plan.amount
        crossed = [t for t in sorted(rules.thresholds) if used >= t]
        cur = plan.currency
        base = f"budget:{plan.budget_id}:{plan.start.isoformat()}"
        share = pct(st.spent, plan.amount)
        if crossed:
            threshold = crossed[-1]
            if st.spent > plan.amount:
                text = (
                    f"🔴 Te pasaste del presupuesto {plan.name}: llevas {money(st.spent, cur)} "
                    f"de {money(plan.amount, cur)} ({share}), "
                    f"{money(st.spent - plan.amount, cur)} de más."
                )
            elif st.spent == plan.amount:
                text = (
                    f"🔴 Agotaste el presupuesto {plan.name}: {money(plan.amount, cur)} gastados."
                )
            else:
                days_left = (plan.end - today).days
                text = (
                    f"🟠 Presupuesto {plan.name} al {share}: llevas {money(st.spent, cur)} de "
                    f"{money(plan.amount, cur)}. Te quedan {money(st.remaining, cur)} para "
                    f"{days_left} {'día' if days_left == 1 else 'días'}."
                )
            out.append(Alert(f"{base}:{threshold}", Priority.BUDGET, text))
        elif st.exhausted_on is not None and st.elapsed_days >= rules.pace_min_days:
            out.append(
                Alert(
                    f"{base}:pace",
                    Priority.BUDGET,
                    f"🟡 A este ritmo, el presupuesto {plan.name} se agota "
                    f"{when(st.exhausted_on, today)}, antes de fin de mes: llevas "
                    f"{money(st.spent, cur)} de {money(plan.amount, cur)} ({share}).",
                )
            )
    return out


# --------------------------------------------------------------------------- anomalies


@dataclass(frozen=True)
class AnomalyRules:
    default_currency: str = "PEN"
    lookback_days: int = 3
    """Only movements dated in the last N days are checked (older ones were already seen)."""
    duplicate_window_days: int = 2
    merchant_min_history: int = 3
    merchant_factor: Decimal = Decimal("2.5")
    merchant_min_delta: Decimal = Decimal(50)
    large_amount: Decimal = Decimal(500)
    """A first charge from a merchant above this (default currency) is flagged."""


def _merchant_key(m: Movement) -> str:
    name = normalize_merchant(m.counterparty)
    if not name or name == "no name":
        name = normalize_merchant(m.description)
    return name


def _label(m: Movement) -> str:
    if m.counterparty and normalize_merchant(m.counterparty) not in ("", "no name"):
        return m.counterparty
    return m.description


def _order(m: Movement) -> tuple[date, int, str]:
    return (m.date, int(m.id) if m.id.isdigit() else 0, m.id)


def anomaly_alerts(movements: list[Movement], today: date, rules: AnomalyRules) -> list[Alert]:
    """``movements``: withdrawals and others from the history window up to today."""
    spends = [m for m in movements if m.type == "withdrawal" and m.amount > 0]
    by_key: dict[tuple[str, str], list[Movement]] = {}
    for m in spends:
        by_key.setdefault((_merchant_key(m), m.currency), []).append(m)
    since = today - timedelta(days=rules.lookback_days - 1)
    out: list[Alert] = []
    for m in sorted((m for m in spends if since <= m.date <= today), key=_order):
        key = _merchant_key(m)
        if not key:
            continue
        peers = [x for x in by_key[(key, m.currency)] if x.id != m.id]
        cur = m.currency

        twin = next(
            (
                x
                for x in sorted(peers, key=_order)
                if x.amount == m.amount
                and abs((x.date - m.date).days) <= rules.duplicate_window_days
                and _order(x) < _order(m)
            ),
            None,
        )
        if twin is not None:
            out.append(
                Alert(
                    f"dup:{twin.id}:{m.id}",
                    Priority.ANOMALY,
                    f"⚠️ ¿Cobro duplicado? {_label(m)} te cobró {money(m.amount, cur)} el "
                    f"{twin.date.strftime('%d/%m')} (#{twin.id}) y otra vez el "
                    f"{m.date.strftime('%d/%m')} (#{m.id}). Si no lo reconoces, revísalo con tu "
                    f"banco.",
                )
            )
            continue

        prior = [x for x in peers if _order(x) < _order(m)]
        if len(prior) >= rules.merchant_min_history:
            typical = statistics.median(x.amount for x in prior)
            if (
                m.amount >= typical * rules.merchant_factor
                and m.amount - typical >= rules.merchant_min_delta
            ):
                out.append(
                    Alert(
                        f"anomaly:{m.id}",
                        Priority.ANOMALY,
                        f"🔎 Cargo inusual en {_label(m)}: {money(m.amount, cur)} el "
                        f"{m.date.strftime('%d/%m')} (#{m.id}). Ahí sueles gastar alrededor de "
                        f"{money(typical, cur)} (mediana de tus últimos {len(prior)} cargos).",
                    )
                )
            continue

        if prior:
            continue
        # First time at this merchant.
        if cur != rules.default_currency:
            out.append(
                Alert(
                    f"anomaly:{m.id}",
                    Priority.ANOMALY,
                    f"🌎 Cargo en {cur} de un comercio nuevo: {_label(m)}, "
                    f"{money(m.amount, cur)} el {m.date.strftime('%d/%m')} (#{m.id}). ¿Lo "
                    f"reconoces?",
                )
            )
        elif m.amount >= rules.large_amount:
            out.append(
                Alert(
                    f"anomaly:{m.id}",
                    Priority.ANOMALY,
                    f"🔎 Cargo alto en un comercio nuevo: {_label(m)}, {money(m.amount, cur)} el "
                    f"{m.date.strftime('%d/%m')} (#{m.id}). ¿Lo reconoces?",
                )
            )
    return out


# --------------------------------------------------------------------------- due dates


@dataclass(frozen=True)
class Due:
    key: str
    name: str
    day: date
    amount: str | None = None
    details: list[str] = field(default_factory=list)


def _paid_window(repeat_freq: str | None) -> int:
    return 5 if repeat_freq == "weekly" else 20


def bill_dues(bills: Iterable[Bill], today: date, days_ahead: int) -> list[Due]:
    """Expected payments of active bills in ``[today, today + days_ahead]`` not yet paid.

    A pay date counts as paid if Firefly linked a payment to the bill in the days before it.
    """
    out: list[Due] = []
    horizon = today + timedelta(days=days_ahead)
    for bill in bills:
        if not bill.active:
            continue
        paid = [d.date() for d in bill.paid_dates]
        for pay in sorted({d.date() for d in bill.pay_dates}):
            if not today <= pay <= horizon:
                continue
            window_start = pay - timedelta(days=_paid_window(bill.repeat_freq))
            if any(window_start <= p <= max(pay, today) for p in paid):
                continue
            cur = bill.currency_code or "PEN"
            amount = (
                money(bill.amount_max, cur)
                if bill.amount_min == bill.amount_max
                else f"entre {money(bill.amount_min, cur)} y {money(bill.amount_max, cur)}"
            )
            out.append(Due(f"bill:{bill.id}:{pay.isoformat()}", bill.name, pay, amount))
    return out


def next_monthly(day_of_month: int, today: date) -> date:
    def on(year: int, month: int) -> date:
        return date(year, month, min(day_of_month, calendar.monthrange(year, month)[1]))

    this = on(today.year, today.month)
    if this >= today:
        return this
    year, month = (today.year + 1, 1) if today.month == 12 else (today.year, today.month + 1)
    return on(year, month)


def card_dues(accounts: Iterable[Account], today: date, days_ahead: int) -> list[Due]:
    """Credit cards (asset accounts with role ``ccAsset``) whose monthly payment is near."""
    out: list[Due] = []
    for acc in accounts:
        if not acc.active or acc.account_role != "ccAsset" or acc.monthly_payment_date is None:
            continue
        due = next_monthly(acc.monthly_payment_date.day, today)
        if (due - today).days > days_ahead:
            continue
        cur = acc.currency_code or "PEN"
        amount = (
            f"saldo usado {money(-acc.current_balance, cur)}" if acc.current_balance < 0 else None
        )
        out.append(Due(f"card:{acc.id}:{due.isoformat()}", f"el pago de {acc.name}", due, amount))
    return out


def recurring_dues(recurrences: Iterable[Recurrence], today: date, days_ahead: int) -> list[Due]:
    """Active recurring expenses Firefly will record in ``[today, today + days_ahead]``.

    Firefly creates the transaction by itself on that day; the alert is so the money is there.
    """
    out: list[Due] = []
    horizon = today + timedelta(days=days_ahead)
    for rec in recurrences:
        tx = rec.first
        if not rec.active or rec.type is not TransactionType.WITHDRAWAL or tx is None:
            continue
        days = {d for r in rec.repetitions for d in r.occurrences}
        if not days:
            days = {
                next_monthly(int(r.moment), today)
                for r in rec.repetitions
                if r.type == "monthly" and r.moment.isdigit()
            }
        for day in sorted(days):
            if not today <= day <= horizon:
                continue
            if rec.first_date and day < rec.first_date:
                continue
            if rec.repeat_until and day > rec.repeat_until:
                continue
            cur = tx.currency_code or "PEN"
            account = f" (de {tx.source_name})" if tx.source_name else ""
            out.append(
                Due(
                    f"recurring:{rec.id}:{day.isoformat()}",
                    f"{rec.title}{account}",
                    day,
                    money(abs(tx.amount), cur),
                )
            )
    return out


def due_alerts(dues: Iterable[Due], today: date) -> list[Alert]:
    out = []
    for d in sorted(dues, key=lambda d: d.day):
        text = f"📅 Vence {d.name} {when(d.day, today)}"
        text += f": {d.amount}." if d.amount else "."
        out.append(Alert(d.key, Priority.DUE, text))
    return out
