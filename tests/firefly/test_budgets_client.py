"""Firefly budgets, limits and bills through the client, against the fake Firefly."""

import json
from datetime import date
from decimal import Decimal

import pytest

from headless_et.alerts.engine import FireflyDues
from headless_et.budgets import FireflyBudgets, SetOutcome

pytestmark = pytest.mark.anyio
TODAY = date(2026, 12, 13)


async def test_plans_come_from_limits_or_the_auto_amount(fake, client):
    food = fake.add_budget("Restaurantes")
    fake.add_limit(food, "2026-12-01", "2026-12-31", "800.00")
    fake.add_limit(food, "2026-11-01", "2026-11-30", "700.00")
    fake.add_budget(
        "Taxis",
        auto_budget_type="reset",
        auto_budget_amount="150.00",
        auto_budget_period="monthly",
        currency_code="PEN",
    )
    fake.add_budget("Sin monto")
    fake.add_budget("Viejo", active=False)

    budgets = FireflyBudgets(client)
    plans = {p.name: p for p in await budgets.plans(date(2026, 12, 1), date(2026, 12, 31))}
    assert set(plans) == {"Restaurantes", "Taxis"}
    assert plans["Restaurantes"].amount == Decimal("800.00")
    assert plans["Restaurantes"].start == date(2026, 12, 1)
    assert plans["Taxis"].amount == Decimal("150.00")
    assert plans["Taxis"].end == date(2026, 12, 31)
    assert await budgets.names() == ["Restaurantes", "Taxis", "Sin monto"]


async def test_set_monthly_creates_budget_and_this_months_limit(fake, client):
    result = await FireflyBudgets(client).set_monthly("Restaurantes", Decimal("800"), "PEN", TODAY)
    assert result.outcome is SetOutcome.CREATED
    budget = fake.budgets[result.budget_id]
    assert budget["auto_budget_type"] == "reset"
    assert budget["auto_budget_amount"] == "800"
    assert budget["auto_budget_period"] == "monthly"
    assert budget["auto_budget_currency_code"] == "PEN"
    [limit] = fake.limits.values()
    assert limit["start"][:10] == "2026-12-01" and limit["end"][:10] == "2026-12-31"
    assert limit["amount"] == "800"


async def test_set_monthly_updates_existing_budget_and_limit(fake, client):
    food = fake.add_budget("restaurantes")
    limit_id = fake.add_limit(food, "2026-12-01", "2026-12-31", "600.00")
    result = await FireflyBudgets(client).set_monthly(
        "Restaurantes", Decimal("850.50"), "PEN", TODAY
    )
    assert result.outcome is SetOutcome.UPDATED and result.budget_id == food
    assert fake.limits[limit_id]["amount"] == "850.50"
    assert len(fake.limits) == 1
    puts = [json.loads(r.content) for r in fake.writes() if r.method == "PUT"]
    assert puts[0]["auto_budget_amount"] == "850.50"


async def test_dues_from_bills_and_credit_cards(fake, client):
    fake.add_bill("Netflix", pay_dates=["2026-12-15T00:00:00-05:00"])
    fake.add_bill(
        "Luz",
        pay_dates=["2026-12-14T00:00:00-05:00"],
        paid_dates=[{"date": "2026-12-10T00:00:00-05:00", "transaction_group_id": "9"}],
    )
    fake.add_account(
        "Visa BCP",
        "-1234.50",
        account_role="ccAsset",
        monthly_payment_date="2026-01-16T00:00:00-05:00",
    )
    fake.add_account("Ahorros", "5000.00", account_role="savingAsset")
    dues = await FireflyDues(client).upcoming(TODAY, 3)
    assert [(d.name, d.day, d.amount) for d in dues] == [
        ("Netflix", date(2026, 12, 15), "S/ 40.00"),
        ("el pago de Visa BCP", date(2026, 12, 16), "saldo usado S/ 1,234.50"),
    ]
