"""A small, fixed ledger for unit tests and evals. «Today» is Sunday 2026-12-13."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

from headless_et.agent.ledger_view import Balance, LedgerSnapshot, Movement

TODAY = date(2026, 12, 13)

# (day, type, amount, currency, description, counterparty, category, tags)
_MONTHLY = [
    (1, "deposit", "6500.00", "PEN", "sueldo", "ACME SAC", "Sueldo", ()),
    (2, "withdrawal", "1800.00", "PEN", "alquiler", "Inmobiliaria Sol", "Vivienda", ()),
    (5, "withdrawal", "15.99", "USD", "netflix", "Netflix", "Suscripciones", ()),
    (10, "withdrawal", "129.90", "PEN", "internet y celular", "Movistar", "Servicios", ()),
]

_BY_MONTH: dict[int, list[tuple]] = {
    9: [
        (4, "withdrawal", "412.30", "PEN", "compras semana", "Plaza Vea", "Supermercado", ()),
        (18, "withdrawal", "356.80", "PEN", "compras quincena", "Tottus", "Supermercado", ()),
        (7, "withdrawal", "86.50", "PEN", "cena", "La Lucha", "Restaurantes", ()),
        (21, "withdrawal", "142.00", "PEN", "almuerzo familiar", "Panchita", "Restaurantes", ()),
        (12, "withdrawal", "18.00", "PEN", "taxi", None, None, ("telegram",)),
        (25, "withdrawal", "220.00", "PEN", "zapatillas", "Saga Falabella", "Ropa", ()),
    ],
    10: [
        (3, "withdrawal", "398.45", "PEN", "compras semana", "Plaza Vea", "Supermercado", ()),
        (17, "withdrawal", "441.10", "PEN", "compras quincena", "Wong", "Supermercado", ()),
        (9, "withdrawal", "64.00", "PEN", "pizza", "La Pizzería", "Restaurantes", ()),
        (24, "withdrawal", "188.40", "PEN", "aniversario", "Maido", "Restaurantes", ()),
        (14, "withdrawal", "22.50", "PEN", "taxi", None, None, ("telegram",)),
        (28, "withdrawal", "35.00", "PEN", "farmacia", None, None, ("telegram",)),
        (15, "deposit", "800.00", "PEN", "freelance web", "Cliente Lima", "Freelance", ()),
    ],
    11: [
        (2, "withdrawal", "455.20", "PEN", "compras semana", "Plaza Vea", "Supermercado", ()),
        (16, "withdrawal", "389.75", "PEN", "compras quincena", "Tottus", "Supermercado", ()),
        (8, "withdrawal", "97.00", "PEN", "cena", "La Lucha", "Restaurantes", ()),
        (15, "withdrawal", "210.60", "PEN", "cumpleaños", "Central", "Restaurantes", ()),
        (22, "withdrawal", "58.30", "PEN", "almuerzo", "Panchita", "Restaurantes", ()),
        (11, "withdrawal", "19.00", "PEN", "taxi", None, None, ("telegram",)),
        (20, "withdrawal", "1250.00", "PEN", "pasajes cusco", "LATAM", "Viajes", ()),
        (27, "withdrawal", "16.00", "PEN", "estacionamiento", None, None, ("telegram",)),
    ],
    12: [
        (6, "withdrawal", "432.15", "PEN", "compras semana", "Plaza Vea", "Supermercado", ()),
        (4, "withdrawal", "73.80", "PEN", "cena", "La Lucha", "Restaurantes", ()),
        (11, "withdrawal", "156.20", "PEN", "almuerzo equipo", "Isolina", "Restaurantes", ()),
        (12, "withdrawal", "21.00", "PEN", "taxi", None, None, ("telegram",)),
        (12, "withdrawal", "899.00", "PEN", "regalo navidad", "Ripley", "Regalos", ()),
        (8, "transfer", "1000.00", "PEN", "ahorro", None, None, ()),
    ],
}


def snapshot() -> LedgerSnapshot:
    movements: list[Movement] = []
    next_id = 100
    for month in (9, 10, 11, 12):
        rows = list(_BY_MONTH[month])
        rows += [r for r in _MONTHLY if month < 12 or r[0] <= TODAY.day]
        for day, kind, amount, currency, desc, cp, cat, tags in rows:
            next_id += 1
            account = "Wise" if currency == "USD" else "BCP Ahorros"
            movements.append(
                Movement(
                    id=str(next_id),
                    date=date(2026, month, day),
                    type=kind,
                    amount=Decimal(amount),
                    currency=currency,
                    description=desc,
                    counterparty=cp,
                    category=cat,
                    tags=tags,
                    account=account,
                )
            )
    balances = [
        Balance("BCP Ahorros", "PEN", Decimal("8450.75")),
        Balance("Interbank Sueldo", "PEN", Decimal("3210.40")),
        Balance("Wise", "USD", Decimal("320.00")),
    ]
    return LedgerSnapshot(movements=movements, balances=balances)
