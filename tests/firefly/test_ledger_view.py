from datetime import date
from decimal import Decimal

import pytest

from headless_et.agent import FireflyLedgerView

pytestmark = pytest.mark.anyio


async def test_balances_skip_inactive_and_excluded_accounts(client, fake):
    fake.add_account("BCP", "8450.75")
    fake.add_account("Interbank", "3210.40")
    fake.add_account("Wise", "320.00", currency_code="USD")
    fake.add_account("Cerrada", "99.00", active=False)
    fake.add_account("Inversión", "5000.00", include_net_worth=False)
    fake.add_account("Plaza Vea", "0", type="expense")
    balances = await FireflyLedgerView(client).balances()
    assert [(b.account, b.currency, b.amount) for b in balances] == [
        ("BCP", "PEN", Decimal("8450.75")),
        ("Interbank", "PEN", Decimal("3210.40")),
        ("Wise", "USD", Decimal("320.00")),
    ]


async def test_movements_are_flat_and_in_range(client, fake):
    fake.add(
        date=date(2026, 12, 4),
        amount="73.8",
        description="cena",
        destination_name="La Lucha",
        category_name="Restaurantes",
    )
    fake.add(date=date(2026, 11, 30), amount="10", description="fuera de rango")
    fake.add(
        date=date(2026, 12, 1),
        amount="6500",
        description="sueldo",
        type="deposit",
        source_name="ACME",
        destination_name="BCP",
    )
    rows = await FireflyLedgerView(client).movements(date(2026, 12, 1), date(2026, 12, 13))
    by_desc = {m.description: m for m in rows}
    assert set(by_desc) == {"cena", "sueldo"}
    cena = by_desc["cena"]
    assert (cena.amount, cena.counterparty, cena.category, cena.account) == (
        Decimal("73.8"),
        "La Lucha",
        "Restaurantes",
        "Visa",
    )
    assert by_desc["sueldo"].type == "deposit" and by_desc["sueldo"].account == "BCP"
