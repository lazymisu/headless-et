"""Tool definitions the model sees, and the code that runs them."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any

from pydantic import Field, ValidationError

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
    },
}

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
            },
        },
    },
]


class BudgetStatusInput(p._Input):
    month: str | None = Field(default=None, pattern=r"^\d{4}-\d{2}$")


class BudgetProposalInput(p._Input):
    name: str = Field(min_length=1, max_length=60)
    amount: Decimal = Field(gt=0)
    currency: str | None = None


@dataclass(frozen=True)
class ProposedBudget:
    name: str
    amount: Decimal
    currency: str


BudgetProposer = Callable[[ProposedBudget], Awaitable[str]]


class ProposalInput(p._Input):
    description: str = Field(min_length=1, max_length=120)
    amount: Decimal = Field(gt=0)
    currency: str | None = None
    day: date | None = Field(default=None, alias="date")


@dataclass(frozen=True)
class ProposedExpense:
    description: str
    amount: Decimal
    currency: str
    date: date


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
            movements = (
                await view.movements(start, min(end, ctx.today)) if start <= ctx.today else []
            )
            with_amount = {pl.name for pl in plans}
            return {
                "month": start.isoformat()[:7],
                "budgets": [st.to_dict() for st in statuses(plans, movements, ctx.today)],
                "budgets_without_amount": [
                    n for n in await ctx.budgets.names() if n not in with_amount
                ],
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
                )
            )
            return {
                "status": status,
                "note": (
                    "La persona ya ve el borrador con botones Guardar/Cancelar. El presupuesto no "
                    "cambia hasta que lo confirme."
                ),
            }
    raise ToolError(f"herramienta desconocida: {name}")
