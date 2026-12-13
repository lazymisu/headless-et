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
