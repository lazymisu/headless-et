"""Tool definitions the model sees, and the code that runs them."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any

from pydantic import Field, ValidationError

from headless_et.accounts import (
    GROUPS,
    AccountBook,
    AccountChange,
    AccountGroupChange,
    Group,
    NewAccount,
    NewRecurring,
    RecurringChange,
    budget_name,
    fmt_money,
    next_monthly_date,
    pick_default,
)
from headless_et.agent import primitives as p
from headless_et.agent.ledger_view import LedgerView
from headless_et.agent.numbers import user_amount_is_grounded
from headless_et.budgets.plans import BudgetSource, month_bounds
from headless_et.budgets.status import statuses

_PERIOD_PROPS: dict[str, Any] = {
    "period": {
        "type": "string",
        "enum": list(p.Period.__args__),  # type: ignore[attr-defined]
        "description": "Periodo relativo a hoy, calculado por el código. Úsalo o start/end.",
    },
    "start": {"type": "string", "format": "date", "description": "YYYY-MM-DD, inclusive"},
    "end": {"type": "string", "format": "date", "description": "YYYY-MM-DD, inclusive"},
}

_FILTERS: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "description": "Filtros opcionales. Todos los textos ignoran mayúsculas y tildes.",
    "properties": {
        "type": {
            "type": "string",
            "enum": ["expense", "income", "transfer", "all"],
            "description": "Por defecto expense (gastos).",
        },
        "categories": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Coincide si la categoría contiene alguno de estos textos.",
        },
        "text": {
            "type": "array",
            "items": {"type": "string"},
            "description": (
                "Coincide si descripción, comercio o categoría contiene alguno de estos textos. "
                "Útil porque muchos gastos registrados por chat no tienen categoría."
            ),
        },
        "counterparty": {"type": "string", "description": "Comercio o contraparte (contiene)."},
        "tag": {"type": "string"},
        "currency": {"type": "string", "description": "Código ISO: PEN, USD, EUR..."},
        "uncategorized_only": {"type": "boolean"},
        "min_amount": {"type": "string", "description": "Monto mínimo, como texto decimal."},
        "max_amount": {"type": "string", "description": "Monto máximo, como texto decimal."},
        "group": {
            "type": "string",
            "enum": list(GROUPS),
            "description": (
                "Solo movimientos de las cuentas de este grupo. Sin él: personal y familiar juntos."
            ),
        },
    },
}
_GROUP_PROP: dict[str, Any] = {"type": "string", "enum": list(GROUPS)}

TOOLS: list[dict[str, Any]] = [
    {
        "name": "list_movements",
        "description": (
            "Lista movimientos del libro contable (Firefly III) con su id, fecha, descripción, "
            "comercio, categoría y monto ya formateado, más el total de todos los que coinciden. "
            "Úsalo para ver el detalle, buscar un movimiento concreto o descubrir cómo están "
            "descritos/categorizados los gastos antes de agregarlos."
        ),
        "input_schema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                **_PERIOD_PROPS,
                "filters": _FILTERS,
                "sort": {
                    "type": "string",
                    "enum": ["date_desc", "date_asc", "amount_desc", "amount_asc"],
                },
                "limit": {"type": "integer", "minimum": 1, "maximum": 50},
            },
        },
    },
    {
        "name": "aggregate",
        "description": (
            "Suma, cuenta y promedia movimientos de un periodo, opcionalmente agrupados "
            "(categoría, comercio, descripción, etiqueta, presupuesto, cuenta, mes, semana, día "
            "o día de la semana), con participación porcentual de cada grupo. Con "
            "compare_previous=true compara contra el periodo anterior de igual duración y da la "
            "diferencia y el cambio porcentual. Nunca mezcla monedas: devuelve un bloque por "
            "moneda. Úsalo para cualquier total, promedio, ranking o comparación."
        ),
        "input_schema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                **_PERIOD_PROPS,
                "filters": _FILTERS,
                "group_by": {"type": "string", "enum": list(p.GroupBy.__args__)},  # type: ignore[attr-defined]
                "top": {"type": "integer", "minimum": 1, "maximum": 50},
                "compare_previous": {"type": "boolean"},
            },
        },
    },
    {
        "name": "project",
        "description": (
            "Proyecta el saldo disponible hasta una fecha futura: saldo actual de las cuentas de "
            "activo + (ingreso medio - gasto medio mensual de los últimos meses completos) x "
            "meses hasta la fecha - gastos planeados. Devuelve si alcanza, cuánto se podría "
            "gastar sin quedar en negativo y cuánto dejando un mes de gastos de colchón. Úsalo "
            "para preguntas como «¿me alcanza para…?» o «¿cuánto tendré en marzo?». Los montos "
            "de 'planned' deben ser cifras que el usuario escribió; si no te dio el costo, "
            "proyecta sin 'planned' o pregúntale."
        ),
        "input_schema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["until"],
            "properties": {
                "until": {
                    "type": "string",
                    "description": "YYYY-MM-DD, o YYYY-MM para el último día de ese mes.",
                },
                "planned": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "additionalProperties": False,
                        "required": ["description", "amount"],
                        "properties": {
                            "description": {"type": "string"},
                            "amount": {
                                "type": "string",
                                "description": "Monto tal como lo escribió el usuario.",
                            },
                            "currency": {"type": "string"},
                        },
                    },
                },
                "lookback_months": {"type": "integer", "minimum": 1, "maximum": 12},
                "group": {
                    **_GROUP_PROP,
                    "description": "Proyectar solo las cuentas de este grupo. Sin él: ambos.",
                },
            },
        },
    },
    {
        "name": "propose_expense",
        "description": (
            "Prepara un BORRADOR de gasto y le muestra al usuario botones para confirmarlo o "
            "cancelarlo. No escribe nada en el libro: solo se registra si el usuario toca "
            "«Registrar». Úsalo cuando el usuario cuente un gasto que no pudo leer el parser "
            "rápido. El monto debe ser uno que el usuario escribió literalmente."
        ),
        "input_schema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["description", "amount"],
            "properties": {
                "description": {
                    "type": "string",
                    "description": "Corta, en minúsculas, p. ej. «almuerzo con el equipo».",
                },
                "amount": {"type": "string", "description": "Monto tal como lo escribió."},
                "currency": {"type": "string", "description": "PEN, USD o EUR."},
                "date": {"type": "string", "format": "date", "description": "YYYY-MM-DD"},
                "group": {
                    **_GROUP_PROP,
                    "description": (
                        "Solo si la persona lo dijo o es obvio por el contexto. Si no, omítelo: "
                        "el borrador lo deduce del historial o le pregunta con botones."
                    ),
                },
            },
        },
    },
]


TOOLS += [
    {
        "name": "budget_status",
        "description": (
            "Estado de los presupuestos mensuales de la persona (definidos en Firefly): monto, "
            "gastado, restante, % usado, proyección a fin de mes al ritmo actual y fecha en que "
            "se agotaría. Un gasto cuenta para un presupuesto si Firefly lo tiene asignado a él "
            "o, si no tiene presupuesto, si su categoría se llama igual. Úsalo para «¿cómo voy "
            "con mis presupuestos?», «¿cuánto me queda para restaurantes?» o antes de proponer "
            "un presupuesto nuevo."
        ),
        "input_schema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "month": {
                    "type": "string",
                    "description": "YYYY-MM. Por defecto el mes actual.",
                },
                "group": {**_GROUP_PROP, "description": "Solo los presupuestos de este grupo."},
            },
        },
    },
    {
        "name": "propose_budget",
        "description": (
            "Prepara un BORRADOR para fijar (o cambiar) un presupuesto mensual y le muestra a la "
            "persona botones para confirmarlo. No escribe nada: solo se guarda en Firefly si "
            "toca «Guardar». Aplica desde el mes actual y se renueva cada mes. Usa como nombre "
            "la categoría a la que corresponde (mira las categorías con aggregate agrupando por "
            "category si dudas), para que los gastos de esa categoría cuenten. El monto debe ser "
            "uno que la persona escribió literalmente."
        ),
        "input_schema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["name", "amount"],
            "properties": {
                "name": {"type": "string", "description": "P. ej. «Restaurantes»."},
                "amount": {"type": "string", "description": "Monto mensual tal como lo escribió."},
                "currency": {"type": "string", "description": "PEN, USD o EUR."},
                "group": {
                    **_GROUP_PROP,
                    "description": (
                        "Grupo del presupuesto (por defecto personal). Un presupuesto familiar "
                        "solo cuenta los gastos de las cuentas familiares."
                    ),
                },
            },
        },
    },
]


class BudgetStatusInput(p._Input):
    month: str | None = Field(default=None, pattern=r"^\d{4}-\d{2}$")
    group: Group | None = None


class BudgetProposalInput(p._Input):
    name: str = Field(min_length=1, max_length=60)
    amount: Decimal = Field(gt=0)
    currency: str | None = None
    group: Group = "personal"


@dataclass(frozen=True)
class ProposedBudget:
    name: str
    amount: Decimal
    currency: str
    group: Group = "personal"


BudgetProposer = Callable[[ProposedBudget], Awaitable[str]]


class ProposalInput(p._Input):
    description: str = Field(min_length=1, max_length=120)
    amount: Decimal = Field(gt=0)
    currency: str | None = None
    day: date | None = Field(default=None, alias="date")
    group: Group | None = None


@dataclass(frozen=True)
class ProposedExpense:
    description: str
    amount: Decimal
    currency: str
    date: date
    group: Group | None = None


Proposer = Callable[[ProposedExpense], Awaitable[str]]


@dataclass
class TurnContext:
    today: date
    default_currency: str
    user_texts: list[str]
    """Everything the user wrote in this conversation: amounts the model passes must be here."""
    propose: Proposer | None = None
    budgets: BudgetSource | None = None
    propose_budget: BudgetProposer | None = None
    book: AccountBook | None = None
    propose_action: ActionProposer | None = None
    proposals: int = 0
    max_proposals: int = 5
    results: list[str] = field(default_factory=list)


class ToolError(Exception):
    """A problem the model can fix (bad input, ungrounded amount). Returned with is_error."""


async def run_tool(name: str, raw: dict[str, Any], view: LedgerView, ctx: TurnContext) -> str:
    try:
        result = await _dispatch(name, raw, view, ctx)
    except ValidationError as exc:
        errors = "; ".join(f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in exc.errors())
        raise ToolError(f"entrada inválida: {errors}") from exc
    except ValueError as exc:
        raise ToolError(str(exc)) from exc
    text = json.dumps(result, ensure_ascii=False, default=str)
    ctx.results.append(text)
    return text


def _check_user_amount(amount: Decimal, ctx: TurnContext, what: str) -> None:
    if not user_amount_is_grounded(amount, ctx.user_texts):
        raise ToolError(
            f"el monto {amount} de {what} no aparece en lo que escribió el usuario. No inventes "
            "ni estimes montos: pregúntale la cifra."
        )


async def _dispatch(name: str, raw: dict[str, Any], view: LedgerView, ctx: TurnContext) -> Any:
    match name:
        case "list_movements":
            return await p.list_movements(view, p.ListInput.model_validate(raw), ctx.today)
        case "aggregate":
            return await p.aggregate(view, p.AggregateInput.model_validate(raw), ctx.today)
        case "project":
            args = p.ProjectInput.model_validate(raw)
            for item in args.planned:
                _check_user_amount(item.amount, ctx, f"«{item.description}»")
            return await p.project(view, args, ctx.today, ctx.default_currency)
        case "propose_expense":
            if ctx.propose is None:
                raise ToolError("en este canal no puedo preparar borradores de gastos")
            if ctx.proposals >= ctx.max_proposals:
                raise ToolError("ya preparé demasiados borradores en este mensaje")
            args = ProposalInput.model_validate(raw)
            _check_user_amount(args.amount, ctx, "el gasto")
            proposal = ProposedExpense(
                description=args.description.strip(),
                amount=args.amount,
                currency=(args.currency or ctx.default_currency).upper(),
                date=args.day or ctx.today,
                group=args.group,
            )
            if proposal.date > ctx.today:
                raise ToolError("la fecha del gasto no puede ser futura")
            ctx.proposals += 1
            status = await ctx.propose(proposal)
            return {
                "status": status,
                "note": (
                    "El usuario ya ve el borrador con botones Registrar/Cancelar. No está "
                    "registrado hasta que lo confirme."
                ),
            }
        case "budget_status":
            if ctx.budgets is None:
                raise ToolError("los presupuestos no están disponibles")
            args = BudgetStatusInput.model_validate(raw)
            day = date.fromisoformat(args.month + "-01") if args.month else ctx.today
            start, end = month_bounds(day)
            plans = await ctx.budgets.plans(start, end)
            names = await ctx.budgets.names()
            if args.group:
                plans = [pl for pl in plans if pl.group == args.group]
                names = [n for n in names if budget_name(n, args.group) == n]
            movements = (
                await view.movements(start, min(end, ctx.today)) if start <= ctx.today else []
            )
            with_amount = {pl.name for pl in plans}
            return {
                "month": start.isoformat()[:7],
                "group": args.group or "personal y familiar",
                "budgets": [st.to_dict() for st in statuses(plans, movements, ctx.today)],
                "budgets_without_amount": [n for n in names if n not in with_amount],
            }
        case "propose_budget":
            if ctx.propose_budget is None:
                raise ToolError("en este canal no puedo preparar presupuestos")
            if ctx.proposals >= ctx.max_proposals:
                raise ToolError("ya preparé demasiados borradores en este mensaje")
            args = BudgetProposalInput.model_validate(raw)
            _check_user_amount(args.amount, ctx, "el presupuesto")
            ctx.proposals += 1
            status = await ctx.propose_budget(
                ProposedBudget(
                    name=args.name.strip(),
                    amount=args.amount,
                    currency=(args.currency or ctx.default_currency).upper(),
                    group=args.group,
                )
            )
            return {
                "status": status,
                "note": (
                    "La persona ya ve el borrador con botones Guardar/Cancelar. El presupuesto no "
                    "cambia hasta que lo confirme."
                ),
            }
    if name in _ACCOUNT_TOOLS:
        return await _ACCOUNT_TOOLS[name](raw, ctx)
    raise ToolError(f"herramienta desconocida: {name}")


# --------------------------------------------------------------------------- accounts & recurring

_ACCOUNT_KINDS = ["banco", "ahorro", "efectivo", "tarjeta_credito"]

TOOLS += [
    {
        "name": "list_accounts",
        "description": (
            "Lista las cuentas de activo (bancos, ahorros, efectivo, tarjetas) con su grupo "
            "(personal o familiar), saldo actual y cuál es la cuenta por defecto de cada grupo, "
            "más el saldo total por grupo y moneda. Úsalo para «¿cuánto tengo en las cuentas "
            "familiares?» o antes de proponer cambios de cuentas o recurrentes."
        ),
        "input_schema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {"group": _GROUP_PROP},
        },
    },
    {
        "name": "propose_account",
        "description": (
            "Prepara un BORRADOR para crear una cuenta de activo en un grupo (personal o "
            "familiar). No escribe nada: solo se crea si la persona toca «Confirmar». "
            "tarjeta_credito necesita payment_day (día de pago). El saldo inicial, si lo das, "
            "debe ser una cifra que la persona escribió."
        ),
        "input_schema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["name", "group"],
            "properties": {
                "name": {"type": "string", "description": "P. ej. «BCP familiar»."},
                "group": _GROUP_PROP,
                "kind": {"type": "string", "enum": _ACCOUNT_KINDS},
                "currency": {"type": "string", "description": "PEN, USD o EUR."},
                "opening_balance": {"type": "string", "description": "Tal como lo escribió."},
                "payment_day": {"type": "integer", "minimum": 1, "maximum": 31},
                "main": {
                    "type": "boolean",
                    "description": "Que sea la cuenta por defecto para los gastos del grupo.",
                },
            },
        },
    },
    {
        "name": "propose_account_group",
        "description": (
            "Prepara un BORRADOR para mover una cuenta existente a otro grupo (o marcarla como "
            "la cuenta por defecto del grupo con main=true). Solo cambia al confirmar. Los "
            "movimientos pasados de esa cuenta pasan a contar para el nuevo grupo."
        ),
        "input_schema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["account", "group"],
            "properties": {
                "account": {"type": "string", "description": "Id o nombre de la cuenta."},
                "group": _GROUP_PROP,
                "main": {"type": "boolean"},
            },
        },
    },
    {
        "name": "propose_account_change",
        "description": (
            "Prepara un BORRADOR para renombrar (rename + new_name), archivar (archive: deja de "
            "verse y de usarse, pero sus movimientos se quedan) o eliminar (delete) una cuenta de "
            "activo existente. Solo cambia al confirmar. Si la persona pide borrar una cuenta que "
            "tiene movimientos, la herramienta se niega y te dice cuántos tiene: explícaselo y "
            "ofrece renombrarla o archivarla; solo si insiste en borrarla con todo, vuelve a "
            "llamarla con delete_history=true. Para «borra mis cuentas y crea X e Y», si las "
            "cuentas tienen historial, renombrarlas suele ser lo que la persona quiere."
        ),
        "input_schema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["account", "action"],
            "properties": {
                "account": {"type": "string", "description": "Id o nombre de la cuenta."},
                "action": {"type": "string", "enum": ["rename", "archive", "delete"]},
                "new_name": {"type": "string", "description": "Solo rename."},
                "delete_history": {
                    "type": "boolean",
                    "description": (
                        "Solo delete: la persona aceptó borrar también los movimientos de la "
                        "cuenta."
                    ),
                },
            },
        },
    },
    {
        "name": "list_recurring",
        "description": (
            "Lista los gastos e ingresos recurrentes que Firefly registra solo (alquiler, "
            "sueldo, suscripciones…) con su monto, frecuencia, próxima fecha, cuenta, grupo y si "
            "están activos, más el total mensual de los recurrentes mensuales activos por grupo "
            "y tipo. Úsalo antes de cambiar uno (necesitas su id)."
        ),
        "input_schema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "group": _GROUP_PROP,
                "kind": {"type": "string", "enum": ["expense", "income"]},
            },
        },
    },
    {
        "name": "propose_recurring",
        "description": (
            "Prepara un BORRADOR de gasto o ingreso recurrente mensual (p. ej. «el alquiler de "
            "1500 se paga el 5 de cada mes de la cuenta familiar», «me pagan 4000 el 28»). No "
            "escribe nada: Firefly lo crea solo si la persona toca «Confirmar», y desde ahí lo "
            "registra cada mes. El monto debe ser uno que la persona escribió. Si hay dos grupos "
            "y no sabes a cuál va, pregúntale antes."
        ),
        "input_schema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["kind", "description", "amount", "day"],
            "properties": {
                "kind": {"type": "string", "enum": ["expense", "income"]},
                "description": {"type": "string", "description": "P. ej. «alquiler»."},
                "amount": {"type": "string", "description": "Monto tal como lo escribió."},
                "currency": {"type": "string"},
                "day": {"type": "integer", "minimum": 1, "maximum": 31},
                "group": _GROUP_PROP,
                "account": {
                    "type": "string",
                    "description": "Id o nombre de la cuenta. Sin él: la cuenta por defecto.",
                },
                "counterparty": {
                    "type": "string",
                    "description": "A quién se paga (gasto) o quién paga (ingreso).",
                },
                "category": {"type": "string"},
                "start_month": {
                    "type": "string",
                    "description": "YYYY-MM si empieza más adelante. Sin él: la próxima fecha.",
                },
            },
        },
    },
    {
        "name": "propose_recurring_change",
        "description": (
            "Prepara un BORRADOR para pausar, reactivar, eliminar o cambiar el monto de un "
            "recurrente existente (id de list_recurring). Solo cambia al confirmar."
        ),
        "input_schema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["recurring_id", "action"],
            "properties": {
                "recurring_id": {"type": "string"},
                "action": {"type": "string", "enum": ["pause", "resume", "delete", "set_amount"]},
                "amount": {
                    "type": "string",
                    "description": "Nuevo monto (solo set_amount), tal como lo escribió.",
                },
            },
        },
    },
]


@dataclass(frozen=True)
class ProposedAction:
    spec: NewAccount | AccountGroupChange | AccountChange | NewRecurring | RecurringChange


ActionProposer = Callable[[ProposedAction], Awaitable[str]]


class _GroupInput(p._Input):
    group: Group | None = None


class RecurringListInput(_GroupInput):
    kind: str | None = Field(default=None, pattern="^(expense|income)$")


class AccountProposalInput(p._Input):
    name: str = Field(min_length=1, max_length=80)
    group: Group
    kind: str = Field(default="banco", pattern="^(banco|ahorro|efectivo|tarjeta_credito)$")
    currency: str | None = None
    opening_balance: Decimal | None = None
    payment_day: int | None = Field(default=None, ge=1, le=31)
    main: bool = False


class AccountGroupInput(p._Input):
    account: str = Field(min_length=1)
    group: Group
    main: bool = False


class AccountChangeInput(p._Input):
    account: str = Field(min_length=1)
    action: str = Field(pattern="^(rename|archive|delete)$")
    new_name: str | None = Field(default=None, max_length=80)
    delete_history: bool = False


class RecurringProposalInput(p._Input):
    kind: str = Field(pattern="^(expense|income)$")
    description: str = Field(min_length=1, max_length=120)
    amount: Decimal = Field(gt=0)
    currency: str | None = None
    day: int = Field(ge=1, le=31)
    group: Group | None = None
    account: str | None = None
    counterparty: str | None = None
    category: str | None = None
    start_month: str | None = Field(default=None, pattern=r"^\d{4}-\d{2}$")


class RecurringChangeInput(p._Input):
    recurring_id: str = Field(min_length=1)
    action: str = Field(pattern="^(pause|resume|delete|set_amount)$")
    amount: Decimal | None = Field(default=None, gt=0)


def _book(ctx: TurnContext) -> AccountBook:
    if ctx.book is None:
        raise ToolError("las cuentas y recurrentes no están disponibles")
    return ctx.book


async def _send(ctx: TurnContext, spec: Any) -> dict[str, Any]:
    if ctx.propose_action is None:
        raise ToolError("en este canal no puedo preparar cambios de cuentas ni recurrentes")
    if ctx.proposals >= ctx.max_proposals:
        raise ToolError("ya preparé demasiados borradores en este mensaje")
    ctx.proposals += 1
    status = await ctx.propose_action(ProposedAction(spec))
    return {
        "status": status,
        "note": (
            "La persona ya ve el borrador con botones Confirmar/Cancelar. No cambia nada hasta "
            "que lo confirme."
        ),
    }


async def _find_account(book: AccountBook, ref: str) -> Any:
    accounts = await book.accounts()
    for a in accounts:
        if a.id == ref.strip():
            return a
    hits = [a for a in accounts if p._fold(ref) in p._fold(a.name)]
    exact = [a for a in hits if p._fold(a.name) == p._fold(ref)]
    if len(exact) == 1 or len(hits) == 1:
        return (exact or hits)[0]
    names = ", ".join(f"{a.name} (#{a.id})" for a in hits or accounts)
    raise ToolError(f"no sé a qué cuenta te refieres con «{ref}». Cuentas: {names}")


async def _list_accounts(raw: dict[str, Any], ctx: TurnContext) -> Any:
    args = _GroupInput.model_validate(raw)
    book = _book(ctx)
    accounts = await book.accounts()
    defaults = {g: pick_default(accounts, g) for g in GROUPS}
    shown = [a for a in accounts if args.group is None or a.group == args.group]
    totals: dict[tuple[str, str], Decimal] = {}
    for a in shown:
        if a.include_net_worth:
            key = (a.group, a.currency)
            totals[key] = totals.get(key, Decimal(0)) + a.balance
    return {
        "accounts": [
            {
                "id": a.id,
                "name": a.name,
                "group": a.group,
                "role": a.role,
                "balance": fmt_money(a.balance, a.currency),
                "default_for_group": (d := defaults.get(a.group)) is not None and d.id == a.id,
            }
            for a in shown
        ],
        "total_by_group": [
            {"group": g, "currency": c, "balance": fmt_money(t, c)}
            for (g, c), t in sorted(totals.items())
        ],
        "groups_in_use": await book.groups_in_use(),
    }


async def _propose_account(raw: dict[str, Any], ctx: TurnContext) -> Any:
    args = AccountProposalInput.model_validate(raw)
    book = _book(ctx)
    if args.opening_balance is not None:
        _check_user_amount(abs(args.opening_balance), ctx, "el saldo inicial")
    if args.kind == "tarjeta_credito" and not args.payment_day:
        raise ToolError("para una tarjeta de crédito necesito el día de pago: pregúntaselo")
    if any(p._fold(a.name) == p._fold(args.name) for a in await book.accounts()):
        raise ToolError(f"ya existe una cuenta llamada «{args.name}»")
    spec = NewAccount(
        name=args.name.strip(),
        group=args.group,
        kind=args.kind,  # type: ignore[arg-type]
        currency=(args.currency or ctx.default_currency).upper(),
        opening_balance=args.opening_balance,
        payment_day=args.payment_day,
        main=args.main,
    )
    return await _send(ctx, spec)


async def _propose_account_group(raw: dict[str, Any], ctx: TurnContext) -> Any:
    args = AccountGroupInput.model_validate(raw)
    account = await _find_account(_book(ctx), args.account)
    if account.group == args.group and (account.main or not args.main):
        raise ToolError(f"la cuenta {account.name} ya está en el grupo {args.group}")
    spec = AccountGroupChange(
        account_id=account.id,
        account_name=account.name,
        group=args.group,
        previous_group=account.group,
        main=args.main,
    )
    return await _send(ctx, spec)


async def _propose_account_change(raw: dict[str, Any], ctx: TurnContext) -> Any:
    args = AccountChangeInput.model_validate(raw)
    book = _book(ctx)
    account = await _find_account(book, args.account)
    new_name = (args.new_name or "").strip() or None
    count = 0
    if args.action == "rename":
        if new_name is None:
            raise ToolError("falta el nombre nuevo (new_name)")
        if p._fold(new_name) == p._fold(account.name):
            raise ToolError(f"la cuenta ya se llama «{account.name}»")
        if any(
            p._fold(a.name) == p._fold(new_name) and a.id != account.id
            for a in await book.accounts()
        ):
            raise ToolError(f"ya existe otra cuenta llamada «{new_name}»")
    elif args.action == "delete":
        count = await book.transaction_count(account.id)
        if count and not args.delete_history:
            raise ToolError(
                f"la cuenta {account.name} tiene {count} movimiento(s) y borrarla los borra "
                "también. No preparé nada: explícaselo y ofrécele renombrarla o archivarla "
                "(se conserva el historial). Solo si insiste en borrarla con todo, llama de nuevo "
                "con delete_history=true."
            )
    spec = AccountChange(
        account_id=account.id,
        account_name=account.name,
        action=args.action,  # type: ignore[arg-type]
        new_name=new_name if args.action == "rename" else None,
        transactions=count,
    )
    return await _send(ctx, spec)


async def _list_recurring(raw: dict[str, Any], ctx: TurnContext) -> Any:
    args = RecurringListInput.model_validate(raw)
    items = [
        r
        for r in await _book(ctx).recurrences()
        if (args.group is None or (r.group or "personal") == args.group)
        and (args.kind is None or r.kind == args.kind)
    ]
    totals: dict[tuple[str, str, str], Decimal] = {}
    for r in items:
        if r.active and r.schedule.startswith("mensual"):
            key = (r.group or "personal", r.kind, r.currency)
            totals[key] = totals.get(key, Decimal(0)) + r.amount
    return {
        "recurring": [
            {
                "id": r.id,
                "kind": r.kind,
                "title": r.title,
                "amount": fmt_money(r.amount, r.currency),
                "schedule": r.schedule,
                "next_date": r.next_date.isoformat() if r.next_date else None,
                "account": r.account_name,
                "group": r.group,
                "counterparty": r.counterparty,
                "category": r.category,
                "active": r.active,
            }
            for r in items
        ],
        "monthly_totals_of_active": [
            {"group": g, "kind": k, "currency": c, "total": fmt_money(t, c)}
            for (g, k, c), t in sorted(totals.items())
        ],
    }


async def _propose_recurring(raw: dict[str, Any], ctx: TurnContext) -> Any:
    args = RecurringProposalInput.model_validate(raw)
    _check_user_amount(args.amount, ctx, "el recurrente")
    book = _book(ctx)
    if args.account:
        account = await _find_account(book, args.account)
        if args.group and account.group != args.group:
            raise ToolError(f"la cuenta {account.name} es del grupo {account.group}")
    else:
        groups = await book.groups_in_use()
        group = args.group or (groups[0] if len(groups) == 1 else None)
        if group is None:
            raise ToolError("¿es personal o familiar? Pregúntaselo a la persona antes")
        account = await book.default_account(group)
        if account is None:
            raise ToolError(
                f"no hay cuentas en el grupo {group}: propón primero crear una con propose_account"
            )
    not_before = date.fromisoformat(args.start_month + "-01") if args.start_month else None
    spec = NewRecurring(
        kind=args.kind,  # type: ignore[arg-type]
        description=args.description.strip(),
        amount=args.amount,
        currency=(args.currency or ctx.default_currency).upper(),
        group=account.group,
        account_id=account.id,
        account_name=account.name,
        counterparty=(args.counterparty or "").strip() or None,
        category=(args.category or "").strip() or None,
        day=args.day,
        first_date=next_monthly_date(args.day, ctx.today, not_before=not_before),
    )
    return await _send(ctx, spec)


async def _propose_recurring_change(raw: dict[str, Any], ctx: TurnContext) -> Any:
    args = RecurringChangeInput.model_validate(raw)
    current = next(
        (r for r in await _book(ctx).recurrences() if r.id == args.recurring_id.strip()), None
    )
    if current is None:
        raise ToolError("no encontré ese recurrente; usa list_recurring para ver los ids")
    if args.action == "set_amount":
        if args.amount is None:
            raise ToolError("falta el nuevo monto")
        _check_user_amount(args.amount, ctx, "el recurrente")
    spec = RecurringChange(
        recurring_id=current.id,
        title=current.title,
        action=args.action,  # type: ignore[arg-type]
        amount=args.amount if args.action == "set_amount" else None,
        currency=current.currency,
        previous_amount=fmt_money(current.amount, current.currency),
    )
    return await _send(ctx, spec)


_ACCOUNT_TOOLS: dict[str, Callable[[dict[str, Any], TurnContext], Awaitable[Any]]] = {
    "list_accounts": _list_accounts,
    "propose_account": _propose_account,
    "propose_account_group": _propose_account_group,
    "propose_account_change": _propose_account_change,
    "list_recurring": _list_recurring,
    "propose_recurring": _propose_recurring,
    "propose_recurring_change": _propose_recurring_change,
}
