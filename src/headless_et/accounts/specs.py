"""What the bot can ask to change in accounts and recurring transactions.

Each spec is built from a proposal, shown to the person as a draft, and only sent to Firefly
when they confirm it. ``summary()`` is the text of that draft.
"""

from __future__ import annotations

import calendar
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Literal

from pydantic import BaseModel, Field

from headless_et.accounts.groups import Group, label

AccountKind = Literal["banco", "ahorro", "efectivo", "tarjeta_credito"]
KIND_LABELS: dict[str, str] = {
    "banco": "cuenta bancaria",
    "ahorro": "cuenta de ahorros",
    "efectivo": "efectivo",
    "tarjeta_credito": "tarjeta de crédito",
}
_SYMBOLS = {"PEN": "S/", "USD": "US$", "EUR": "€"}


def fmt_money(amount: Decimal, currency: str) -> str:
    q = amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    sign = "-" if q < 0 else ""
    return f"{sign}{_SYMBOLS.get(currency, currency)} {abs(q):,.2f}"


def next_monthly_date(day: int, after: date, *, not_before: date | None = None) -> date:
    """First date strictly after ``after`` (and on/after ``not_before``) on day ``day``.

    Months shorter than ``day`` use their last day, like Firefly does.
    """
    cursor = max(after + timedelta(days=1), not_before or after)
    year, month = cursor.year, cursor.month
    while True:
        candidate = date(year, month, min(day, calendar.monthrange(year, month)[1]))
        if candidate >= cursor:
            return candidate
        year, month = (year + 1, 1) if month == 12 else (year, month + 1)


class NewAccount(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    group: Group
    kind: AccountKind = "banco"
    currency: str = "PEN"
    opening_balance: Decimal | None = None
    payment_day: int | None = Field(default=None, ge=1, le=31)
    """Credit cards: day of the month the statement is due."""
    main: bool = False
    """Default account for this group's expenses."""

    def summary(self) -> str:
        lines = [
            f"Cuenta nueva: {self.name}",
            f"Grupo: {label(self.group)}",
            f"Tipo: {KIND_LABELS[self.kind]} ({self.currency})",
        ]
        if self.opening_balance is not None:
            lines.append(f"Saldo inicial: {fmt_money(self.opening_balance, self.currency)}")
        if self.payment_day:
            lines.append(f"Día de pago: {self.payment_day} de cada mes")
        if self.main:
            lines.append("Será la cuenta por defecto de este grupo.")
        return "\n".join(lines)


class AccountGroupChange(BaseModel):
    account_id: str
    account_name: str
    group: Group
    previous_group: Group
    main: bool = False

    def summary(self) -> str:
        lines = [
            f"Cuenta: {self.account_name}",
            f"Grupo: {label(self.previous_group)} → {label(self.group)}",
        ]
        if self.main:
            lines.append("Será la cuenta por defecto de este grupo.")
        return "\n".join(lines)


AccountAction = Literal["rename", "archive", "delete"]


class AccountChange(BaseModel):
    """Rename, archive (hide, keeping its history) or delete an asset account."""

    account_id: str
    account_name: str
    action: AccountAction
    new_name: str | None = Field(default=None, min_length=1, max_length=80)
    transactions: int = 0
    """How many movements the account has, to warn before deleting it."""

    def summary(self) -> str:
        match self.action:
            case "rename":
                return f"Renombrar la cuenta: {self.account_name} → {self.new_name}"
            case "archive":
                return (
                    f"Archivar la cuenta: {self.account_name}\n"
                    "Deja de aparecer y de usarse para gastos nuevos; sus movimientos se quedan "
                    "en el libro."
                )
        lines = [f"Eliminar la cuenta: {self.account_name}"]
        if self.transactions:
            lines.append(
                f"⚠️ Tiene {self.transactions} movimiento(s): Firefly los borrará también y "
                "no se puede deshacer."
            )
        else:
            lines.append("No tiene movimientos.")
        return "\n".join(lines)


class NewRecurring(BaseModel):
    kind: Literal["expense", "income"]
    description: str = Field(min_length=1, max_length=120)
    amount: Decimal = Field(gt=0)
    currency: str = "PEN"
    group: Group
    account_id: str
    account_name: str
    counterparty: str | None = None
    """Who is paid (expense) or who pays (income). Defaults to the description."""
    category: str | None = None
    day: int = Field(ge=1, le=31)
    first_date: date

    def summary(self) -> str:
        what = "Gasto recurrente" if self.kind == "expense" else "Ingreso recurrente"
        lines = [
            f"{what}: {self.description}",
            f"Monto: {fmt_money(self.amount, self.currency)} cada mes, el día {self.day}",
            f"Grupo: {label(self.group)} (cuenta {self.account_name})",
        ]
        if self.counterparty and self.counterparty != self.description:
            who = "Pago a" if self.kind == "expense" else "Pagador"
            lines.append(f"{who}: {self.counterparty}")
        if self.category:
            lines.append(f"Categoría: {self.category}")
        lines.append(f"Primera vez: {self.first_date.strftime('%d/%m/%Y')}")
        lines.append("Firefly lo registrará solo cada mes.")
        return "\n".join(lines)


RecurringAction = Literal["pause", "resume", "delete", "set_amount"]
_ACTION_LABELS = {
    "pause": "Pausar",
    "resume": "Reactivar",
    "delete": "Eliminar",
    "set_amount": "Cambiar el monto de",
}


class RecurringChange(BaseModel):
    recurring_id: str
    title: str
    action: RecurringAction
    amount: Decimal | None = Field(default=None, gt=0)
    currency: str = "PEN"
    previous_amount: str | None = None

    def summary(self) -> str:
        lines = [f"{_ACTION_LABELS[self.action]} el recurrente: {self.title}"]
        if self.action == "set_amount" and self.amount is not None:
            if self.previous_amount:
                lines.append(f"Antes: {self.previous_amount}")
            lines.append(f"Nuevo monto: {fmt_money(self.amount, self.currency)}")
        if self.action == "delete":
            lines.append("Los movimientos que ya creó se quedan en el libro.")
        if self.action == "pause":
            lines.append("Dejará de registrarse hasta que lo reactives.")
        return "\n".join(lines)
