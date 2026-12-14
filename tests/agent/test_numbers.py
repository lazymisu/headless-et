from datetime import date
from decimal import Decimal as D

import pytest

from headless_et.agent.numbers import (
    extract_numbers,
    number_values,
    ungrounded_numbers,
    user_amount_is_grounded,
)

TODAY = date(2026, 12, 13)


@pytest.mark.parametrize(
    ("text", "value"),
    [
        ("S/ 1,234.50", D("1234.50")),
        ("1.234,50 soles", D("1234.50")),
        ("US$ 12", D("12")),
        ("15.3%", D("15.3")),
        ("2 mil", D("2000")),
        ("3k", D("3000")),
        ("-S/ 50.00", D("50")),
    ],
)
def test_reads_common_notations(text, value):
    (token,) = extract_numbers(text)
    assert value in token.values


def test_ambiguous_separator_yields_both_readings():
    (token,) = extract_numbers("1,234")
    assert token.values == {D("1234"), D("1.234")}


def test_money_never_has_three_decimals():
    (token,) = extract_numbers("S/ 7,000")
    assert token.values == {D("7000")}


def test_dates_are_not_figures():
    assert extract_numbers("el 13/12/2026 y el 2026-12-01 a las 14:30") == []


def test_grounded_answer_passes():
    allowed = number_values('{"total": "S/ 1,234.50", "change": "12.5%"}')
    answer = "Gastaste S/ 1,234.50 en 3 categorías, 12.5% más que en 2025."
    assert ungrounded_numbers(answer, allowed, today=TODAY) == []


def test_invented_amount_is_caught():
    allowed = number_values('{"total": "S/ 1,234.50"}')
    answer = "Gastaste S/ 1,234.50; si sigues así llegarás a S/ 1,500.00."
    assert ungrounded_numbers(answer, allowed, today=TODAY) == ["S/ 1,500.00"]


def test_rounding_is_caught():
    allowed = number_values('{"total": "S/ 1,234.50"}')
    assert ungrounded_numbers("unos S/ 1,200", allowed, today=TODAY) == ["S/ 1,200"]


def test_large_plain_count_must_be_grounded():
    assert ungrounded_numbers("tienes 45 movimientos", set(), today=TODAY) == ["45"]


def test_user_amount_grounding():
    assert user_amount_is_grounded(D("3500"), ["el viaje cuesta 3,500 soles"])
    assert user_amount_is_grounded(D("2000"), ["unos 2 mil"])
    assert not user_amount_is_grounded(D("3000"), ["¿me alcanza para viajar en marzo?"])
