"""Agent tools for groups, accounts and recurring transactions."""

import json
from datetime import date
from decimal import Decimal

import pytest

from headless_et.accounts import GroupAccount, InMemoryAccountBook, RecurringInfo
from headless_et.agent.ledger_view import Balance, InMemoryLedgerView, LedgerSnapshot, Movement
from headless_et.agent.tools import ToolError, TurnContext, run_tool
from headless_et.budgets import BudgetPlan, InMemoryBudgets

pytestmark = pytest.mark.anyio
TODAY = date(2026, 12, 13)


@pytest.fixture
def anyio_backend():
    return "asyncio"


def acc(id_, name, group, balance, **kw):
    return GroupAccount(
        id=id_, name=name, group=group, currency="PEN", balance=Decimal(balance), **kw
    )


def mv(id_, day, amount, group, *, category=None, type_="withdrawal", budget=None):
    return Movement(
        id=str(id_),
        date=day,
        type=type_,
        amount=Decimal(amount),
        currency="PEN",
        description=f"m{id_}",
        category=category,
        budget=budget,
        group=group,
    )


MOVES = [
    mv(1, date(2026, 12, 2), "100", "personal", category="Supermercado"),
    mv(2, date(2026, 12, 3), "300", "familiar", category="Supermercado"),
    mv(3, date(2026, 12, 4), "50", "familiar", category="Restaurantes"),
    mv(4, date(2026, 11, 28), "4000", "personal", type_="deposit"),
    mv(5, date(2026, 11, 5), "1200", "familiar"),
]
VIEW = InMemoryLedgerView(
    LedgerSnapshot(
        movements=MOVES,
        balances=[
            Balance("BCP", "PEN", Decimal("2000"), "personal"),
            Balance("Interbank Casa", "PEN", Decimal("5000"), "familiar"),
        ],
    )
)


class Recorder:
    def __init__(self):
        self.specs = []

    async def __call__(self, proposal):
        self.specs.append(proposal.spec)
        return "borrador enviado"


def make_ctx(*texts, recurrences=None, accounts=None, budgets=None, counts=None):
    book = InMemoryAccountBook(
        accounts
        if accounts is not None
        else [
            acc("1", "BCP", "personal", "2000"),
            acc("3", "Interbank Casa", "familiar", "5000"),
            acc("4", "Visa Casa", "familiar", "-200", role="ccAsset"),
        ],
        recurrences or [],
        transaction_counts=counts,
    )
    rec = Recorder()
    ctx = TurnContext(
        today=TODAY,
        default_currency="PEN",
        user_texts=list(texts) or ["x"],
        book=book,
        propose_action=rec,
        budgets=budgets,
    )
    return ctx, rec


async def call(name, args, ctx):
    return json.loads(await run_tool(name, args, VIEW, ctx))


async def test_aggregate_filters_and_groups_by_group():
    ctx, _ = make_ctx()
    r = await call("aggregate", {"period": "this_month", "filters": {"group": "familiar"}}, ctx)
    assert r["by_currency"][0]["total"] == "S/ 350.00"
    r = await call("aggregate", {"period": "this_month", "group_by": "group"}, ctx)
    assert {g["key"]: g["total"] for g in r["by_currency"][0]["groups"]} == {
        "familiar": "S/ 350.00",
        "personal": "S/ 100.00",
    }


async def test_project_one_group_uses_only_its_balances():
    ctx, _ = make_ctx()
    r = await call("project", {"until": "2026-12", "group": "familiar", "lookback_months": 1}, ctx)
    row = r["by_currency"][0]
    assert row["current_balance"] == "S/ 5,000.00"
    assert row["avg_monthly_income"] == "S/ 0.00"
    assert row["avg_monthly_expenses"] == "S/ 1,200.00"


async def test_budget_status_by_group_counts_only_that_group():
    plans = [
        BudgetPlan(
            "1", "Supermercado", Decimal("500"), "PEN", date(2026, 12, 1), date(2026, 12, 31)
        ),
        BudgetPlan(
            "2",
            "Supermercado (Familiar)",
            Decimal("800"),
            "PEN",
            date(2026, 12, 1),
            date(2026, 12, 31),
        ),
    ]
    ctx, _ = make_ctx(budgets=InMemoryBudgets(plans))
    r = await call("budget_status", {}, ctx)
    spent = {b["budget"]: b["spent"] for b in r["budgets"]}
    assert spent == {"Supermercado": "S/ 100.00", "Supermercado (Familiar)": "S/ 300.00"}
    r = await call("budget_status", {"group": "familiar"}, ctx)
    assert [b["budget"] for b in r["budgets"]] == ["Supermercado (Familiar)"]


async def test_list_accounts_with_totals_and_defaults():
    ctx, _ = make_ctx()
    r = await call("list_accounts", {}, ctx)
    defaults = {a["name"] for a in r["accounts"] if a["default_for_group"]}
    assert defaults == {"BCP", "Interbank Casa"}
    totals = {t["group"]: t["balance"] for t in r["total_by_group"]}
    assert totals == {"familiar": "S/ 4,800.00", "personal": "S/ 2,000.00"}
    r = await call("list_accounts", {"group": "personal"}, ctx)
    assert [a["name"] for a in r["accounts"]] == ["BCP"]


async def test_propose_recurring_uses_group_default_account_and_next_date():
    ctx, rec = make_ctx("el alquiler de 1500 se paga el 5 de la cuenta familiar")
    await call(
        "propose_recurring",
        {
            "kind": "expense",
            "description": "alquiler",
            "amount": "1500",
            "day": 5,
            "group": "familiar",
        },
        ctx,
    )
    [spec] = rec.specs
    assert (spec.account_id, spec.group, spec.first_date) == ("3", "familiar", date(2027, 1, 5))
    assert "Monto: S/ 1,500.00 cada mes, el día 5" in spec.summary()


async def test_propose_recurring_asks_for_group_and_grounds_the_amount():
    ctx, rec = make_ctx("netflix 45 el 10")
    with pytest.raises(ToolError, match="personal o familiar"):
        await run_tool(
            "propose_recurring",
            {"kind": "expense", "description": "netflix", "amount": "45", "day": 10},
            VIEW,
            ctx,
        )
    with pytest.raises(ToolError, match="no aparece"):
        await run_tool(
            "propose_recurring",
            {
                "kind": "expense",
                "description": "netflix",
                "amount": "49",
                "day": 10,
                "group": "personal",
            },
            VIEW,
            ctx,
        )
    # Naming the account is enough to know the group.
    await call(
        "propose_recurring",
        {
            "kind": "expense",
            "description": "netflix",
            "amount": "45",
            "day": 10,
            "account": "visa casa",
        },
        ctx,
    )
    assert rec.specs[0].account_id == "4" and rec.specs[0].group == "familiar"


async def test_propose_recurring_in_group_without_accounts():
    ctx, _ = make_ctx("sueldo 4000 el 28", accounts=[acc("1", "BCP", "personal", "0")])
    await run_tool(
        "propose_recurring",
        {"kind": "income", "description": "sueldo", "amount": "4000", "day": 28},
        VIEW,
        ctx,
    )
    with pytest.raises(ToolError, match="no hay cuentas en el grupo familiar"):
        await run_tool(
            "propose_recurring",
            {
                "kind": "income",
                "description": "x",
                "amount": "4000",
                "day": 28,
                "group": "familiar",
            },
            VIEW,
            ctx,
        )


async def test_recurring_list_and_change():
    recs = [
        RecurringInfo(
            "9",
            "expense",
            "alquiler",
            Decimal("1500"),
            "PEN",
            True,
            "3",
            "Interbank Casa",
            "familiar",
            schedule="mensual, día 5",
        ),
        RecurringInfo(
            "10",
            "income",
            "sueldo",
            Decimal("4000"),
            "PEN",
            True,
            "1",
            "BCP",
            "personal",
            schedule="mensual, día 28",
        ),
    ]
    ctx, rec = make_ctx("súbelo a 1600", recurrences=recs)
    r = await call("list_recurring", {"group": "familiar"}, ctx)
    assert [x["title"] for x in r["recurring"]] == ["alquiler"]
    assert r["monthly_totals_of_active"] == [
        {"group": "familiar", "kind": "expense", "currency": "PEN", "total": "S/ 1,500.00"}
    ]
    await call(
        "propose_recurring_change",
        {"recurring_id": "9", "action": "set_amount", "amount": "1600"},
        ctx,
    )
    assert rec.specs[0].previous_amount == "S/ 1,500.00"
    with pytest.raises(ToolError, match="no encontré"):
        await run_tool(
            "propose_recurring_change", {"recurring_id": "77", "action": "pause"}, VIEW, ctx
        )


async def test_account_proposals():
    ctx, rec = make_ctx("crea la cuenta BBVA casa con 300")
    await call(
        "propose_account",
        {"name": "BBVA Casa", "group": "familiar", "opening_balance": "300"},
        ctx,
    )
    with pytest.raises(ToolError, match="día de pago"):
        await run_tool(
            "propose_account",
            {"name": "Amex", "group": "personal", "kind": "tarjeta_credito"},
            VIEW,
            ctx,
        )
    with pytest.raises(ToolError, match="ya existe"):
        await run_tool("propose_account", {"name": "bcp", "group": "personal"}, VIEW, ctx)
    await call("propose_account_group", {"account": "BCP", "group": "familiar"}, ctx)
    assert [type(s).__name__ for s in rec.specs] == ["NewAccount", "AccountGroupChange"]
    assert rec.specs[1].previous_group == "personal"


async def test_account_change_renames_and_archives():
    ctx, rec = make_ctx("renombra BCP a Personal", counts={"1": 12})
    await call(
        "propose_account_change",
        {"account": "BCP", "action": "rename", "new_name": "Personal"},
        ctx,
    )
    await call("propose_account_change", {"account": "Interbank", "action": "archive"}, ctx)
    assert [(s.action, s.account_id, s.new_name) for s in rec.specs] == [
        ("rename", "1", "Personal"),
        ("archive", "3", None),
    ]
    assert "BCP → Personal" in rec.specs[0].summary()
    with pytest.raises(ToolError, match="nombre nuevo"):
        await run_tool("propose_account_change", {"account": "BCP", "action": "rename"}, VIEW, ctx)
    with pytest.raises(ToolError, match="ya existe otra"):
        await run_tool(
            "propose_account_change",
            {"account": "BCP", "action": "rename", "new_name": "visa casa"},
            VIEW,
            ctx,
        )


async def test_deleting_an_account_with_history_needs_explicit_consent():
    ctx, rec = make_ctx(
        "borra las 2 cuentas actuales y crea dos nuevas llamadas Personal y Familiar",
        counts={"1": 12},
    )
    with pytest.raises(ToolError, match="12 movimiento"):
        await run_tool("propose_account_change", {"account": "BCP", "action": "delete"}, VIEW, ctx)
    assert rec.specs == []
    # Without movements there is nothing to lose.
    await call("propose_account_change", {"account": "Visa Casa", "action": "delete"}, ctx)
    assert "No tiene movimientos" in rec.specs[-1].summary()
    # The person insisted, knowing the history goes too: the draft warns again.
    await call(
        "propose_account_change",
        {"account": "BCP", "action": "delete", "delete_history": True},
        ctx,
    )
    assert rec.specs[-1].transactions == 12
    assert "⚠️ Tiene 12 movimiento(s)" in rec.specs[-1].summary()


async def test_replacing_accounts_by_renaming_and_creating():
    """«borra las 2 cuentas y crea Personal y Familiar» done the safe way."""
    ctx, rec = make_ctx(
        "borra las 2 cuentas actuales y crea dos nuevas llamadas Personal y Familiar",
        accounts=[acc("1", "Cuenta principal", "personal", "500")],
        counts={"1": 30},
    )
    await call(
        "propose_account_change",
        {"account": "Cuenta principal", "action": "rename", "new_name": "Personal"},
        ctx,
    )
    await call("propose_account", {"name": "Familiar", "group": "familiar", "main": True}, ctx)
    assert [type(s).__name__ for s in rec.specs] == ["AccountChange", "NewAccount"]
    book = ctx.book
    await book.change_account(rec.specs[0])
    await book.create_account(rec.specs[1])
    assert {a.name: a.group for a in await book.accounts()} == {
        "Personal": "personal",
        "Familiar": "familiar",
    }
