"""The three read primitives the agent uses: list, aggregate and project.

All arithmetic on money happens here, in ``Decimal``. The model only chooses filters, periods
and groupings; it never adds, averages or extrapolates a figure itself. Results come back with
amounts already formatted, so the model can quote them verbatim.
"""

from __future__ import annotations

import calendar
import unicodedata
from collections import defaultdict
from collections.abc import Callable, Iterable
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from headless_et.agent.ledger_view import Balance, LedgerView, Movement

CENT = Decimal("0.01")
MAX_RANGE_DAYS = 366 * 3
_SYMBOLS = {"PEN": "S/", "USD": "US$", "EUR": "€"}
_TYPE_ALIASES = {"expense": "withdrawal", "income": "deposit", "transfer": "transfer"}
UNCATEGORIZED = "(sin categoría)"
_MONTHS_ES = [
    "enero",
    "febrero",
    "marzo",
    "abril",
    "mayo",
    "junio",
    "julio",
    "agosto",
    "septiembre",
    "octubre",
    "noviembre",
    "diciembre",
]

Period = Literal[
    "today",
    "yesterday",
    "this_week",
    "last_week",
    "this_month",
    "last_month",
    "last_7_days",
    "last_30_days",
    "last_3_months",
    "last_6_months",
    "last_12_months",
    "this_year",
    "last_year",
]


def money(amount: Decimal, currency: str) -> str:
    q = amount.quantize(CENT, rounding=ROUND_HALF_UP)
    sign = "-" if q < 0 else ""
    return f"{sign}{_SYMBOLS.get(currency, currency)} {abs(q):,.2f}"


def pct(part: Decimal, whole: Decimal) -> str | None:
    if whole == 0:
        return None
    return f"{(part * 100 / whole).quantize(Decimal('0.1'), rounding=ROUND_HALF_UP)}%"


def _fold(text: str | None) -> str:
    text = unicodedata.normalize("NFKD", text or "")
    return "".join(c for c in text if not unicodedata.combining(c)).casefold().strip()


def _month_end(d: date) -> date:
    return d.replace(day=calendar.monthrange(d.year, d.month)[1])


def _add_months(d: date, months: int) -> date:
    y, m = divmod(d.month - 1 + months, 12)
    year, month = d.year + y, m + 1
    return date(year, month, min(d.day, calendar.monthrange(year, month)[1]))


def resolve_period(period: Period, today: date) -> tuple[date, date]:
    month_start = today.replace(day=1)
    match period:
        case "today":
            return today, today
        case "yesterday":
            d = today - timedelta(days=1)
            return d, d
        case "this_week":
            return today - timedelta(days=today.weekday()), today
        case "last_week":
            start = today - timedelta(days=today.weekday() + 7)
            return start, start + timedelta(days=6)
        case "this_month":
            return month_start, today
        case "last_month":
            end = month_start - timedelta(days=1)
            return end.replace(day=1), end
        case "last_7_days":
            return today - timedelta(days=6), today
        case "last_30_days":
            return today - timedelta(days=29), today
        case "last_3_months" | "last_6_months" | "last_12_months":
            n = int(period.split("_")[1])
            return _add_months(month_start, -(n - 1)), today
        case "this_year":
            return today.replace(month=1, day=1), today
        case "last_year":
            return date(today.year - 1, 1, 1), date(today.year - 1, 12, 31)
    raise ValueError(period)


def previous_period(start: date, end: date) -> tuple[date, date]:
    """Whole months vs. the months before; month to date vs. the same days last month."""
    if start.day == 1 and end == _month_end(end):
        months = (end.year - start.year) * 12 + end.month - start.month + 1
        p_start = _add_months(start, -months)
        return p_start, start - timedelta(days=1)
    if start.day == 1 and (start.year, start.month) == (end.year, end.month):
        # Month to date: the same days of the previous month.
        p_start = _add_months(start, -1)
        return p_start, min(_add_months(end, -1), _month_end(p_start))
    p_end = start - timedelta(days=1)
    return p_end - (end - start), p_end


# --------------------------------------------------------------------------- inputs


class _Input(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Filters(_Input):
    type: Literal["expense", "income", "transfer", "all"] = "expense"
    categories: list[str] | None = None
    """Match if the category contains any of these (case and accents ignored)."""
    text: list[str] | None = None
    """Match if description, counterparty or category contains any of these."""
    counterparty: str | None = None
    tag: str | None = None
    currency: str | None = None
    uncategorized_only: bool = False
    min_amount: Decimal | None = None
    max_amount: Decimal | None = None
    group: Literal["personal", "familiar"] | None = None
    """Only movements of accounts in this group. None: both groups together."""

    def match(self, m: Movement) -> bool:
        if self.group and (m.group or "personal") != self.group:
            return False
        if self.type != "all" and m.type != _TYPE_ALIASES[self.type]:
            return False
        if self.currency and m.currency.upper() != self.currency.upper():
            return False
        if self.uncategorized_only and m.category:
            return False
        if self.categories and not any(_fold(c) in _fold(m.category) for c in self.categories):
            return False
        if self.text:
            haystack = " ".join(_fold(x) for x in (m.description, m.counterparty, m.category))
            if not any(_fold(t) in haystack for t in self.text):
                return False
        if self.counterparty and _fold(self.counterparty) not in _fold(m.counterparty):
            return False
        if self.tag and _fold(self.tag) not in {_fold(t) for t in m.tags}:
            return False
        if self.min_amount is not None and m.amount < self.min_amount:
            return False
        return not (self.max_amount is not None and m.amount > self.max_amount)


class PeriodInput(_Input):
    period: Period | None = None
    start: date | None = None
    end: date | None = None

    @model_validator(mode="after")
    def _one_way(self) -> PeriodInput:
        if self.period is None and (self.start is None or self.end is None):
            raise ValueError("indica 'period' o bien 'start' y 'end'")
        if self.start and self.end and self.start > self.end:
            raise ValueError("'start' es posterior a 'end'")
        return self

    def resolve(self, today: date) -> tuple[date, date]:
        if self.start and self.end:
            start, end = self.start, self.end
        else:
            assert self.period is not None
            start, end = resolve_period(self.period, today)
        if (end - start).days > MAX_RANGE_DAYS:
            raise ValueError("el rango máximo es de 3 años")
        return start, end


class ListInput(PeriodInput):
    filters: Filters = Field(default_factory=Filters)
    sort: Literal["date_desc", "date_asc", "amount_desc", "amount_asc"] = "date_desc"
    limit: int = Field(default=20, ge=1, le=50)


GroupBy = Literal[
    "none",
    "category",
    "counterparty",
    "description",
    "tag",
    "budget",
    "account",
    "group",
    "month",
    "week",
    "day",
    "weekday",
]


class AggregateInput(PeriodInput):
    filters: Filters = Field(default_factory=Filters)
    group_by: GroupBy = "none"
    top: int = Field(default=15, ge=1, le=50)
    compare_previous: bool = False


class PlannedExpense(_Input):
    description: str
    amount: Decimal = Field(gt=0)
    currency: str | None = None


class ProjectInput(_Input):
    until: str
    """``YYYY-MM-DD``, or ``YYYY-MM`` for the end of that month."""
    planned: list[PlannedExpense] = Field(default_factory=list)
    lookback_months: int = Field(default=3, ge=1, le=12)
    group: Literal["personal", "familiar"] | None = None
    """Project only this group's accounts and movements. None: both together."""

    def until_date(self) -> date:
        if len(self.until) == 7:
            return _month_end(date.fromisoformat(self.until + "-01"))
        return date.fromisoformat(self.until)


# --------------------------------------------------------------------------- helpers


def _period_out(start: date, end: date) -> dict[str, str]:
    return {"start": start.isoformat(), "end": end.isoformat()}


def _totals_by_currency(movements: Iterable[Movement]) -> dict[str, Decimal]:
    totals: dict[str, Decimal] = defaultdict(Decimal)
    for m in movements:
        totals[m.currency] += m.amount
    return dict(totals)


def _key_fn(group_by: GroupBy) -> Callable[[Movement], list[str]]:
    weekdays = ["lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo"]
    match group_by:
        case "category":
            return lambda m: [m.category or UNCATEGORIZED]
        case "counterparty":
            return lambda m: [m.counterparty or "(sin contraparte)"]
        case "description":
            return lambda m: [m.description.strip().lower()]
        case "tag":
            return lambda m: list(m.tags) or ["(sin etiqueta)"]
        case "budget":
            return lambda m: [m.budget or "(sin presupuesto)"]
        case "account":
            return lambda m: [m.account or "(sin cuenta)"]
        case "group":
            return lambda m: [m.group or "personal"]
        case "month":
            return lambda m: [f"{m.date:%Y-%m} ({_MONTHS_ES[m.date.month - 1]})"]
        case "week":
            return lambda m: [f"semana del {(m.date - timedelta(days=m.date.weekday())):%Y-%m-%d}"]
        case "day":
            return lambda m: [m.date.isoformat()]
        case "weekday":
            return lambda m: [weekdays[m.date.weekday()]]
        case _:
            return lambda m: ["total"]


# --------------------------------------------------------------------------- primitives


async def list_movements(view: LedgerView, args: ListInput, today: date) -> dict[str, Any]:
    start, end = args.resolve(today)
    rows = [m for m in await view.movements(start, end) if args.filters.match(m)]
    key: Callable[[Movement], Any] = {
        "date_desc": lambda m: (m.date, m.id),
        "date_asc": lambda m: (m.date, m.id),
        "amount_desc": lambda m: m.amount,
        "amount_asc": lambda m: m.amount,
    }[args.sort]
    rows.sort(key=key, reverse=args.sort.endswith("desc"))
    shown = rows[: args.limit]
    return {
        "period": _period_out(start, end),
        "matching_count": len(rows),
        "shown_count": len(shown),
        "totals_of_all_matching": [
            {"currency": c, "total": money(t, c)} for c, t in _totals_by_currency(rows).items()
        ],
        "movements": [
            {
                "id": m.id,
                "date": m.date.isoformat(),
                "type": m.type,
                "description": m.description,
                "counterparty": m.counterparty,
                "category": m.category,
                "amount": money(m.amount, m.currency),
            }
            for m in shown
        ],
    }


def _aggregate(rows: list[Movement], group_by: GroupBy, top: int) -> list[dict[str, Any]]:
    keyf = _key_fn(group_by)
    by_currency: dict[str, list[Movement]] = defaultdict(list)
    for m in rows:
        by_currency[m.currency].append(m)
    out: list[dict[str, Any]] = []
    for currency, items in sorted(by_currency.items()):
        total = sum((m.amount for m in items), Decimal(0))
        groups: dict[str, list[Movement]] = defaultdict(list)
        for m in items:
            for k in keyf(m):
                groups[k].append(m)
        ordered = sorted(groups.items(), key=lambda kv: (-sum(x.amount for x in kv[1]), kv[0]))
        if group_by in {"month", "week", "day"}:
            ordered.sort(key=lambda kv: kv[0])
        shown, rest = ordered[:top], ordered[top:]
        group_rows = []
        for name, ms in shown:
            g_total = sum((x.amount for x in ms), Decimal(0))
            group_rows.append(
                {
                    "key": name,
                    "total": money(g_total, currency),
                    "count": len(ms),
                    "average": money(g_total / len(ms), currency),
                    "largest": money(max(x.amount for x in ms), currency),
                    "share_of_total": pct(g_total, total),
                }
            )
        entry: dict[str, Any] = {
            "currency": currency,
            "total": money(total, currency),
            "count": len(items),
            "average_per_movement": money(total / len(items), currency),
            "groups": group_rows if group_by != "none" else [],
        }
        if group_by != "none":
            entry["group_count"] = len(groups)
            entry["average_per_group"] = money(total / len(groups), currency)
        if rest:
            r_total = sum((x.amount for _, ms in rest for x in ms), Decimal(0))
            entry["other_groups"] = {
                "groups": len(rest),
                "total": money(r_total, currency),
                "share_of_total": pct(r_total, total),
            }
        out.append(entry)
    return out


async def aggregate(view: LedgerView, args: AggregateInput, today: date) -> dict[str, Any]:
    start, end = args.resolve(today)
    rows = [m for m in await view.movements(start, end) if args.filters.match(m)]
    result: dict[str, Any] = {
        "period": _period_out(start, end),
        "days_in_period": (end - start).days + 1,
        "by_currency": _aggregate(rows, args.group_by, args.top),
    }
    if not rows:
        result["note"] = "ningún movimiento coincide con estos filtros en el periodo"
    if args.compare_previous:
        p_start, p_end = previous_period(start, end)
        prev_rows = [m for m in await view.movements(p_start, p_end) if args.filters.match(m)]
        now_t, prev_t = _totals_by_currency(rows), _totals_by_currency(prev_rows)
        comparison = []
        for c in sorted(set(now_t) | set(prev_t)):
            cur, prev = now_t.get(c, Decimal(0)), prev_t.get(c, Decimal(0))
            comparison.append(
                {
                    "currency": c,
                    "current_total": money(cur, c),
                    "previous_total": money(prev, c),
                    "difference": money(cur - prev, c),
                    "change": pct(cur - prev, prev),
                }
            )
        result["previous_period"] = _period_out(p_start, p_end)
        result["comparison"] = comparison
    return result


async def project(
    view: LedgerView, args: ProjectInput, today: date, default_currency: str
) -> dict[str, Any]:
    until = args.until_date()
    if until < today:
        raise ValueError("'until' debe ser hoy o una fecha futura")
    if (until - today).days > 366 * 2:
        raise ValueError("solo proyecto hasta 2 años hacia adelante")

    # Full months before the current one, so a half-finished month doesn't skew averages.
    lb_end = today.replace(day=1) - timedelta(days=1)
    lb_start = _add_months(lb_end.replace(day=1), -(args.lookback_months - 1))
    history = await view.movements(lb_start, lb_end)
    mtd = await view.movements(today.replace(day=1), today)
    balances: list[Balance] = await view.balances()
    if args.group:
        g = args.group
        history = [m for m in history if (m.group or "personal") == g]
        mtd = [m for m in mtd if (m.group or "personal") == g]
        balances = [b for b in balances if (b.group or "personal") == g]

    months = Decimal(args.lookback_months)
    days_ahead = (until - today).days
    months_ahead = Decimal(days_ahead) / Decimal("30.4375")

    currencies = sorted(
        {b.currency for b in balances}
        | {p.currency or default_currency for p in args.planned}
        | {default_currency}
    )
    out_rows = []
    for c in currencies:
        bal = sum((b.amount for b in balances if b.currency == c), Decimal(0))
        income = sum(
            (m.amount for m in history if m.currency == c and m.type == "deposit"), Decimal(0)
        )
        spend = sum(
            (m.amount for m in history if m.currency == c and m.type == "withdrawal"), Decimal(0)
        )
        avg_in, avg_out = income / months, spend / months
        net = avg_in - avg_out
        expected = bal + net * months_ahead
        planned = [p for p in args.planned if (p.currency or default_currency) == c]
        planned_total = sum((p.amount for p in planned), Decimal(0))
        after = expected - planned_total
        cushion = after - avg_out
        if not (bal or income or spend or planned):
            continue
        out_rows.append(
            {
                "currency": c,
                "current_balance": money(bal, c),
                "avg_monthly_income": money(avg_in, c),
                "avg_monthly_expenses": money(avg_out, c),
                "avg_monthly_net": money(net, c),
                "expected_balance_at_until_before_plans": money(expected, c),
                "planned_expenses": [
                    {"description": p.description, "amount": money(p.amount, c)} for p in planned
                ],
                "planned_total": money(planned_total, c),
                "expected_balance_at_until_after_plans": money(after, c),
                "balance_left_after_keeping_one_month_of_expenses": money(cushion, c),
                "max_spend_without_going_negative": money(max(expected, Decimal(0)), c),
                "max_spend_keeping_one_month_of_expenses": money(
                    max(expected - avg_out, Decimal(0)), c
                ),
                "fits": after >= 0,
                "fits_keeping_one_month_of_expenses": cushion >= 0,
                "this_month_so_far": {
                    "income": money(
                        sum(
                            (m.amount for m in mtd if m.currency == c and m.type == "deposit"),
                            Decimal(0),
                        ),
                        c,
                    ),
                    "expenses": money(
                        sum(
                            (m.amount for m in mtd if m.currency == c and m.type == "withdrawal"),
                            Decimal(0),
                        ),
                        c,
                    ),
                },
            }
        )
    return {
        "today": today.isoformat(),
        "until": until.isoformat(),
        "group": args.group or "personal y familiar juntos",
        "days_ahead": days_ahead,
        "lookback": {**_period_out(lb_start, lb_end), "months": args.lookback_months},
        "lookback_movements": len(history),
        "method": (
            "saldo actual de cuentas de activo + (ingreso medio mensual - gasto medio mensual) x "
            "meses hasta 'until' - gastos planeados. Promedios sobre meses completos anteriores."
        ),
        "by_currency": out_rows,
        **(
            {"warning": "no hay movimientos en el periodo de referencia; la proyección es pobre"}
            if not history
            else {}
        ),
    }
