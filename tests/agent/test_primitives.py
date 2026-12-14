import json
from datetime import date
from decimal import Decimal as D

import pytest

from headless_et.agent import primitives as p
from headless_et.agent.evals.fixture import TODAY, snapshot
from headless_et.agent.evals.grading import load_cases, reference_values
from headless_et.agent.ledger_view import InMemoryLedgerView
from headless_et.agent.tools import ToolError, TurnContext, run_tool

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def view():
    return InMemoryLedgerView(snapshot())


def ctx(*texts, propose=None):
    return TurnContext(today=TODAY, default_currency="PEN", user_texts=list(texts), propose=propose)


async def call(view, name, args, c=None):
    return json.loads(await run_tool(name, args, view, c or ctx("x")))


@pytest.mark.parametrize(
    ("period", "start", "end"),
    [
        ("this_month", date(2026, 12, 1), TODAY),
        ("last_month", date(2026, 11, 1), date(2026, 11, 30)),
        ("this_week", date(2026, 12, 7), TODAY),
        ("last_week", date(2026, 11, 30), date(2026, 12, 6)),
        ("last_3_months", date(2026, 10, 1), TODAY),
        ("last_year", date(2025, 1, 1), date(2025, 12, 31)),
    ],
)
def test_resolve_period(period, start, end):
    assert p.resolve_period(period, TODAY) == (start, end)


async def test_aggregate_by_category_never_mixes_currencies(view):
    r = await call(view, "aggregate", {"period": "last_month", "group_by": "category"})
    pen, usd = r["by_currency"]
    assert (pen["currency"], usd["currency"]) == ("PEN", "USD")
    assert pen["total"] == "S/ 4,425.75"
    assert pen["groups"][0] == {
        "key": "Vivienda",
        "total": "S/ 1,800.00",
        "count": 1,
        "average": "S/ 1,800.00",
        "largest": "S/ 1,800.00",
        "share_of_total": "40.7%",
    }
    assert usd["total"] == "US$ 15.99"


async def test_text_filter_finds_uncategorized_chat_expenses(view):
    r = await call(view, "aggregate", {"period": "this_month", "filters": {"text": ["TAXI"]}})
    assert r["by_currency"][0]["total"] == "S/ 21.00"


async def test_compare_previous_period(view):
    r = await call(
        view,
        "aggregate",
        {
            "start": "2026-11-01",
            "end": "2026-11-30",
            "filters": {"categories": ["restaurantes"]},
            "compare_previous": True,
        },
    )
    # A whole month compares with the whole month before, not with the previous 30 days.
    assert r["previous_period"] == {"start": "2026-10-01", "end": "2026-10-31"}
    (cmp,) = r["comparison"]
    assert cmp["current_total"] == "S/ 365.90"
    assert cmp["previous_total"] == "S/ 252.40"
    assert cmp["difference"] == "S/ 113.50"
    assert cmp["change"] == "45.0%"


def test_previous_period_for_partial_ranges():
    assert p.previous_period(date(2026, 12, 1), date(2026, 12, 13)) == (
        date(2026, 11, 1),
        date(2026, 11, 13),
    )
    assert p.previous_period(date(2026, 12, 5), date(2026, 12, 11)) == (
        date(2026, 11, 28),
        date(2026, 12, 4),
    )
    assert p.previous_period(date(2026, 10, 1), date(2026, 11, 30)) == (
        date(2026, 8, 1),
        date(2026, 9, 30),
    )


async def test_list_sorts_and_totals_all_matches(view):
    r = await call(
        view, "list_movements", {"period": "this_month", "sort": "amount_desc", "limit": 2}
    )
    assert [m["amount"] for m in r["movements"]] == ["S/ 1,800.00", "S/ 899.00"]
    assert r["matching_count"] == 8 and r["shown_count"] == 2
    assert {"currency": "PEN", "total": "S/ 3,512.05"} in r["totals_of_all_matching"]


async def test_project_with_planned_trip(view):
    c = ctx("¿me alcanza? el viaje cuesta 3500 soles")
    r = await call(
        view,
        "project",
        {"until": "2027-03", "planned": [{"description": "viaje", "amount": "3500"}]},
        c,
    )
    pen = r["by_currency"][0]
    assert r["until"] == "2027-03-31" and r["days_ahead"] == 108
    assert pen["current_balance"] == "S/ 11,661.15"
    assert pen["avg_monthly_income"] == "S/ 6,766.67"
    assert pen["avg_monthly_expenses"] == "S/ 3,556.87"
    assert pen["planned_total"] == "S/ 3,500.00"
    assert pen["fits"] is True


async def test_project_rejects_amount_the_user_never_wrote(view):
    with pytest.raises(ToolError, match="no aparece"):
        await run_tool(
            "project",
            {"until": "2027-03", "planned": [{"description": "viaje", "amount": "3000"}]},
            view,
            ctx("¿me alcanza para viajar en marzo?"),
        )


async def test_bad_input_is_a_tool_error(view):
    with pytest.raises(ToolError, match="period"):
        await run_tool("aggregate", {"group_by": "category"}, view, ctx())
    with pytest.raises(ToolError, match="entrada inválida"):
        await run_tool("aggregate", {"period": "ever"}, view, ctx())


async def test_propose_expense_only_with_user_amounts(view):
    sent = []

    async def propose(x):
        sent.append(x)
        return "ok"

    c = ctx("ayer pagué 45 soles de estacionamiento", propose=propose)
    await run_tool(
        "propose_expense",
        {"description": "estacionamiento", "amount": "45", "date": "2026-12-12"},
        view,
        c,
    )
    assert sent[0].amount == D(45) and sent[0].date == date(2026, 12, 12)
    with pytest.raises(ToolError, match="no aparece"):
        await run_tool("propose_expense", {"description": "propina", "amount": "5"}, view, c)
    with pytest.raises(ToolError, match="futura"):
        await run_tool(
            "propose_expense", {"description": "x", "amount": "45", "date": "2027-01-01"}, view, c
        )


async def test_every_eval_reference_resolves():
    for case in load_cases():
        refs = await reference_values(case)
        assert all(refs.values()), case["id"]
