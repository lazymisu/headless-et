"""Amount parsing, per-bank templates and verification of the Claude fallback."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal

import pytest
from conftest import LIMA, load_email

from headless_et.gmail.amounts import money_mentions, parse_money, parse_number
from headless_et.gmail.extractor import ExtractionRejected, RawExtraction, verify
from headless_et.gmail.models import ChargeKind
from headless_et.gmail.templates import (
    BCP,
    INTERBANK,
    TemplateMismatch,
    parse_spanish_datetime,
)


@pytest.mark.parametrize(
    ("text", "amount", "currency"),
    [
        ("S/ 45.90", "45.90", "PEN"),
        ("S/. 1,234.50", "1234.50", "PEN"),
        ("US$15.49", "15.49", "USD"),
        ("$ 10", "10", "USD"),
        ("1.234,50 EUR", "1234.50", "EUR"),
        ("120.00 soles", "120.00", "PEN"),
        ("S/ 12,345,678.90", "12345678.90", "PEN"),
    ],
)
def test_parse_money(text: str, amount: str, currency: str) -> None:
    money = parse_money(text)
    assert money is not None
    assert money.amount == Decimal(amount)
    assert money.currency == currency


def test_thousands_separator_is_not_decimal() -> None:
    assert parse_number("1,234") == Decimal("1234")
    assert parse_number("45.9") == Decimal("45.9")


def test_currency_inside_a_word_is_not_money() -> None:
    assert money_mentions("SUSPENDED 45 veces") == []


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("10 de diciembre de 2026 - 01:23 PM", datetime(2026, 12, 10, 13, 23, tzinfo=LIMA)),
        ("10/12/2026 20:58", datetime(2026, 12, 10, 20, 58, tzinfo=LIMA)),
        ("13 dic. 2026 12:05 a.m.", datetime(2026, 12, 13, 0, 5, tzinfo=LIMA)),
        ("2026-12-10", datetime(2026, 12, 10, tzinfo=LIMA)),
        ("mañana", None),
    ],
)
def test_parse_spanish_datetime(text: str, expected: datetime | None) -> None:
    assert parse_spanish_datetime(text, LIMA) == expected


# ------------------------------------------------------------------ templates


def test_bcp_html_purchase() -> None:
    email = load_email("bcp_consumo.eml")
    assert BCP.matches(email)
    charge = BCP.parse(email, LIMA)
    assert charge is not None
    assert charge.kind is ChargeKind.PURCHASE
    assert (charge.amount, charge.currency, charge.amount_text) == (
        Decimal("45.90"),
        "PEN",
        "S/ 45.90",
    )
    assert charge.merchant == "TANTA LARCOMAR"
    assert charge.occurred_at == datetime(2026, 12, 10, 13, 23, tzinfo=LIMA)
    assert charge.card_last4 == "1234"
    assert charge.operation_id == "004512"
    assert charge.warnings == []


def test_interbank_usd_purchase() -> None:
    email = load_email("interbank_consumo_usd.eml")
    assert INTERBANK.matches(email) and not BCP.matches(email)
    charge = INTERBANK.parse(email, LIMA)
    assert charge is not None
    assert (charge.amount, charge.currency) == (Decimal("15.49"), "USD")
    assert charge.merchant == "PAYPAL *NETFLIX.COM"
    assert charge.card_last4 == "9876"
    assert charge.occurred_at == datetime(2026, 12, 10, 20, 58, tzinfo=LIMA)


def test_bcp_refund() -> None:
    charge = BCP.parse(load_email("bcp_devolucion.eml"), LIMA)
    assert charge is not None
    assert charge.kind is ChargeKind.REFUND
    assert charge.amount == Decimal("120.00")


def test_promotion_is_not_a_movement() -> None:
    assert BCP.parse(load_email("bcp_promo.eml"), LIMA) is None


def test_unknown_layout_from_known_bank_raises_mismatch() -> None:
    with pytest.raises(TemplateMismatch):
        BCP.parse(load_email("bcp_consumo_formato_nuevo.eml"), LIMA)


# ------------------------------------------------------------------ Claude verification


def raw(**overrides: object) -> RawExtraction:
    base: dict[str, object] = {
        "is_card_movement": True,
        "kind": "purchase",
        "amount_quote": "S/ 32.00",
        "merchant_quote": "RAPPI PERU",
        "date_quote": "13/12/2026 a las 12:27",
        "card_quote": "terminada en 4455",
    }
    return RawExtraction.model_validate({**base, **overrides})


def test_verified_extraction_reads_values_from_the_email() -> None:
    charge = verify(raw(), load_email("scotiabank_consumo.eml"), LIMA)
    assert charge is not None
    assert (charge.amount, charge.currency) == (Decimal("32.00"), "PEN")
    assert charge.merchant == "RAPPI PERU"
    assert charge.card_last4 == "4455"
    assert charge.occurred_at == datetime(2026, 12, 13, 12, 27, tzinfo=LIMA)
    assert charge.extractor == "claude"
    assert charge.bank == "scotiabank.com.pe"


def test_quote_matching_ignores_line_breaks() -> None:
    charge = verify(
        raw(merchant_quote="S/ 32.00 en RAPPI PERU"), load_email("scotiabank_consumo.eml"), LIMA
    )
    assert charge is not None


@pytest.mark.parametrize(
    "amount_quote",
    [
        "S/ 23.00",  # not in the email: invented
        "32.00",  # in the email, but no currency in the quote
        None,
    ],
)
def test_unverifiable_amount_is_rejected(amount_quote: str | None) -> None:
    with pytest.raises(ExtractionRejected):
        verify(raw(amount_quote=amount_quote), load_email("scotiabank_consumo.eml"), LIMA)


def test_merchant_not_in_email_is_dropped() -> None:
    charge = verify(raw(merchant_quote="Rappi"), load_email("scotiabank_consumo.eml"), LIMA)
    assert charge is not None
    assert charge.merchant == "Rappi"  # matching ignores case
    charge = verify(raw(merchant_quote="Uber Eats"), load_email("scotiabank_consumo.eml"), LIMA)
    assert charge is not None and charge.merchant is None
    assert any("comercio" in w for w in charge.warnings)


def test_not_a_movement() -> None:
    email = load_email("scotiabank_consumo.eml")
    assert verify(raw(is_card_movement=False), email, LIMA) is None
    assert verify(raw(kind="other"), email, LIMA) is None
