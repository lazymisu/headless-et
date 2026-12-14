from datetime import date
from decimal import Decimal

import pytest

from headless_et.telegram.parser import ParseError, parse_expense

TODAY = date(2026, 12, 13)


def p(text: str):
    return parse_expense(text, today=TODAY, default_currency="PEN")


@pytest.mark.parametrize(
    "text,amount,currency,desc,when",
    [
        ("almuerzo 25.50", "25.50", "PEN", "almuerzo", TODAY),
        ("almuerzo 25,50", "25.50", "PEN", "almuerzo", TODAY),
        ("gasté S/ 32 en taxi ayer", "32", "PEN", "taxi", date(2026, 12, 12)),
        ("uber $12,40", "12.40", "USD", "uber", TODAY),
        (
            "supermercado 1.234,56 soles 03/12",
            "1234.56",
            "PEN",
            "supermercado",
            date(2026, 12, 3),
        ),
        ("netflix 44.90 usd", "44.90", "USD", "netflix", TODAY),
        ("pan de yema 8", "8", "PEN", "pan de yema", TODAY),
        ("regalo 100 20/12", "100", "PEN", "regalo", date(2025, 12, 20)),
        (
            "hotel 1,200.00 dólares anteayer",
            "1200.00",
            "USD",
            "hotel",
            date(2026, 12, 11),
        ),
    ],
)
def test_parses(text, amount, currency, desc, when):
    r = p(text)
    assert r.amount == Decimal(amount)
    assert r.currency == currency
    assert r.description == desc
    assert r.date == when


@pytest.mark.parametrize(
    "text", ["", "hola", "taxi 0", "12.50", "taxi 10 y cena 20", "cena 10 31/02"]
)
def test_rejects(text):
    with pytest.raises(ParseError):
        p(text)


@pytest.mark.parametrize(
    "text,amount,desc",
    [
        ("registra almuerzo 25", "25", "almuerzo"),
        ("anota taxi 18", "18", "taxi"),
        ("almuerzo con los chicos del trabajo 45", "45", "almuerzo con los chicos del trabajo"),
        ("cuenta del restaurante 120", "120", "cuenta del restaurante"),
        ("junta de vecinos 50", "50", "junta de vecinos"),
        ("pasaje 2 soles", "2", "pasaje"),
    ],
)
def test_short_notes_still_take_the_fast_path(text, amount, desc):
    r = p(text)
    assert r.amount == Decimal(amount)
    assert r.description == desc


@pytest.mark.parametrize(
    "text",
    [
        # Real message that became an expense of S/ 2.00.
        "borra las 2 cuentas actuales y crea dos nuevas llamadas Personal y Familiar",
        "Borra las 2 cuentas",
        "crea una cuenta BBVA con 300",
        "cambia el presupuesto de restaurantes a 800",
        "ponme 500 de presupuesto para taxis",
        "pausa el recurrente de 45 de netflix",
        "muéstrame los gastos de los últimos 3 meses",
        "elimina el gasto de 25 de ayer",
        "renombra la cuenta 1 a Personal",
        "transferí 200 a ahorros",
        "me pagaron 4000",
        "mis 2 tarjetas",
        "gastos de 3 meses",
        "taxi 18?",
        "fui al cine con mi familia y después cenamos en el centro 120",
    ],
)
def test_instructions_and_long_text_are_not_expenses(text):
    with pytest.raises(ParseError):
        p(text)
