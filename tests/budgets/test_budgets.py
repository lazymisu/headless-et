import json
from datetime import date
from decimal import Decimal

import pytest

from headless_et.agent.ledger_view import InMemoryLedgerView, LedgerSnapshot, Movement
from headless_et.budgets import (
    BudgetPlan,
    InMemoryBudgets,
    RuleCategorizer,
    compute_status,
    load_rules,
)

pytestmark = pytest.mark.anyio
TODAY = date(2026, 12, 13)
PLAN = BudgetPlan("7", "Restaurantes", Decimal("800"), "PEN", date(2026, 12, 1), date(2026, 12, 31))


def mv(
    id_,
    day,
    amount,
    *,
    category=None,
    budget=None,
    desc="x",
    cp=None,
    type_="withdrawal",
    cur="PEN",
):
    return Movement(
        id=str(id_),
        date=day,
        type=type_,
        amount=Decimal(amount),
        currency=cur,
        description=desc,
        counterparty=cp,
        category=category,
        budget=budget,
    )


def test_status_counts_budget_and_same_named_category():
    movements = [
        mv(1, date(2026, 12, 2), "100", budget="Restaurantes"),
        mv(2, date(2026, 12, 5), "50", category="restaurantes"),  # no budget: by category
        mv(3, date(2026, 12, 6), "70", category="Restaurantes", budget="Viajes"),  # other budget
        mv(4, date(2026, 11, 30), "999", budget="Restaurantes"),  # other month
        mv(5, date(2026, 12, 7), "20", category="Restaurantes", cur="USD"),  # other currency
        mv(6, date(2026, 12, 8), "30", category="Restaurantes", type_="deposit"),
        mv(7, date(2026, 12, 9), "370", budget="RESTAURANTES"),
    ]
    st = compute_status(PLAN, movements, TODAY)
    assert st.spent == Decimal("520")
    assert st.remaining == Decimal("280")
    # 520 in 13 days -> 1240 in 31 days; 40/day runs out on day 20.
    assert st.projected == Decimal("1240")
    assert st.exhausted_on == date(2026, 12, 20)
    out = st.to_dict()
    assert out["spent"] == "S/ 520.00" and out["used_pct"] == "65.0%"
    assert out["runs_out_on_at_current_pace"] == "2026-12-20"


def test_status_on_track_has_no_exhaustion_date():
    st = compute_status(PLAN, [mv(1, date(2026, 12, 3), "100", budget="Restaurantes")], TODAY)
    assert st.exhausted_on is None and st.label == "en camino"


async def test_in_memory_budgets_set_monthly():
    budgets = InMemoryBudgets([PLAN])
    result = await budgets.set_monthly("restaurantes", Decimal("900"), "PEN", TODAY)
    assert result.outcome == "updated" and result.name == "Restaurantes"
    [plan] = await budgets.plans(date(2026, 12, 1), date(2026, 12, 31))
    assert plan.amount == Decimal("900")


# --------------------------------------------------------------------------- categorizer


def categorizer(movements=(), budgets=None, rules=None):
    view = InMemoryLedgerView(LedgerSnapshot(movements=list(movements)))
    return RuleCategorizer(view, rules=rules, budgets=budgets, today=lambda: TODAY)


async def test_keyword_rules():
    c = categorizer()
    assert (await c.suggest("almuerzo", None)).category == "Restaurantes"
    assert (await c.suggest("taxi al aeropuerto", None)).category == "Transporte"
    assert (await c.suggest("compra", "TAMBO+ SAN ISIDRO")).category == "Supermercado"
    assert (await c.suggest("Farmacia", None)).category == "Salud"
    assert await c.suggest("regalo para mamá", None) is None
    # Whole words only: «metropolitano» is transport, not the «Metro» supermarket.
    assert (await c.suggest("recarga metropolitano", None)).category == "Transporte"


async def test_history_beats_rules_and_budget_is_attached():
    history = [
        mv(1, date(2026, 11, 2), "30", desc="almuerzo", cp="Rústica", category="Trabajo"),
        mv(2, date(2026, 11, 9), "28", desc="almuerzo", cp="Rústica", category="Trabajo"),
        mv(3, date(2026, 10, 9), "40", desc="almuerzo", cp="Rústica", category="Salidas"),
    ]
    c = categorizer(history, budgets=InMemoryBudgets([PLAN]))
    found = await c.suggest("almuerzo", "RUSTICA")
    assert (found.category, found.reason) == ("Trabajo", "history")
    other = await c.suggest("cena", "Otro sitio")
    assert (other.category, other.reason, other.budget) == ("Restaurantes", "rule", "Restaurantes")


async def test_rules_file_extends_defaults(tmp_path):
    path = tmp_path / "rules.json"
    path.write_text(json.dumps({"Gimnasio": ["smart fit", "gym"]}), encoding="utf-8")
    c = categorizer(rules=load_rules(str(path)))
    assert (await c.suggest("mensualidad", "SMART FIT")).category == "Gimnasio"
    assert (await c.suggest("almuerzo", None)).category == "Restaurantes"


async def test_history_failure_falls_back_to_rules():
    class Broken:
        async def movements(self, start, end):
            raise RuntimeError("firefly down")

    c = RuleCategorizer(Broken(), today=lambda: TODAY)
    assert (await c.suggest("taxi", None)).category == "Transporte"
