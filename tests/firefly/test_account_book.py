"""Account groups and recurrences against the fake Firefly API."""

import json
from datetime import date
from decimal import Decimal

import pytest

from headless_et.accounts import (
    AccountChange,
    AccountGroupChange,
    FireflyAccountBook,
    NewAccount,
    NewRecurring,
    RecurringChange,
)
from headless_et.agent import FireflyLedgerView

pytestmark = pytest.mark.anyio
TODAY = date(2026, 12, 13)


def book(client):
    return FireflyAccountBook(client, preferred_account_id="1", today=lambda: TODAY)


def seed(fake):
    personal = fake.add_account("BCP", "1000.00")  # id 1, no notes -> personal
    familiar = fake.add_account("Interbank Casa", "2500.00", notes="grupo: familiar")
    card = fake.add_account(
        "Visa Casa", "-300", notes="Tarjeta\ngrupo: familiar, principal", account_role="ccAsset"
    )
    fake.add_account("Cerrada", "0", notes="grupo: familiar", active=False)
    return personal, familiar, card


async def test_groups_come_from_account_notes(client, fake):
    personal, _, card = seed(fake)
    b = book(client)
    groups = {a.name: a.group for a in await b.accounts()}
    assert groups == {"BCP": "personal", "Interbank Casa": "familiar", "Visa Casa": "familiar"}
    assert await b.groups_in_use() == ["personal", "familiar"]
    assert (await b.default_account("personal")).id == personal
    # «principal» wins over the plain account.
    assert (await b.default_account("familiar")).id == card


async def test_ledger_view_tags_movements_and_balances_with_the_group(client, fake):
    _, familiar, _ = seed(fake)
    fake.add(date=date(2026, 12, 4), amount="80", description="mercado", source_id=familiar)
    fake.add(date=date(2026, 12, 5), amount="20", description="taxi", source_id="1")
    view = FireflyLedgerView(client, directory=book(client))
    rows = {m.description: m.group for m in await view.movements(TODAY.replace(day=1), TODAY)}
    assert rows == {"mercado": "familiar", "taxi": "personal"}
    assert {b.account: b.group for b in await view.balances()}["Interbank Casa"] == "familiar"


async def test_create_family_account_is_shared_and_marked(client, fake):
    seed(fake)
    b = book(client)
    new_id = await b.create_account(
        NewAccount(name="BBVA Casa", group="familiar", opening_balance=Decimal("500"), main=True)
    )
    acc = fake.accounts[new_id]
    assert acc["account_role"] == "sharedAsset"
    assert acc["notes"] == "grupo: familiar, principal"
    assert acc["opening_balance"] == "500" and acc["opening_balance_date"] == "2026-12-13"
    # The old «principal» lost its mark but kept its other notes.
    assert fake.accounts["3"]["notes"] == "grupo: familiar\nTarjeta"
    assert (await b.default_account("familiar")).id == new_id


async def test_credit_card_needs_role_and_payment_day(client, fake):
    b = book(client)
    new_id = await b.create_account(
        NewAccount(name="Visa", group="personal", kind="tarjeta_credito", payment_day=31)
    )
    acc = fake.accounts[new_id]
    assert acc["account_role"] == "ccAsset" and acc["credit_card_type"] == "monthlyFull"
    assert acc["monthly_payment_date"] == "2026-01-31"


async def test_move_account_to_family_group(client, fake):
    seed(fake)
    b = book(client)
    await b.set_account_group(
        AccountGroupChange(
            account_id="1", account_name="BCP", group="familiar", previous_group="personal"
        )
    )
    assert fake.accounts["1"]["notes"] == "grupo: familiar"
    assert {a.id: a.group for a in await b.accounts()}["1"] == "familiar"


async def test_rename_archive_and_delete_accounts(client, fake):
    personal, familiar, card = seed(fake)
    fake.add(date=date(2026, 12, 4), amount="80", description="mercado", source_id=familiar)
    fake.add(date=date(2026, 12, 5), amount="20", description="taxi", source_id=familiar)
    fake.add(date=date(2026, 12, 6), amount="10", description="pan", source_id=personal)
    b = book(client)
    assert await b.transaction_count(familiar) == 2
    assert await b.transaction_count(card) == 0

    await b.change_account(
        AccountChange(account_id=personal, account_name="BCP", action="rename", new_name="Personal")
    )
    assert fake.accounts[personal]["name"] == "Personal"
    # Only the name changes: the group in the notes stays as it was.
    assert json.loads(fake.requests[-1].content) == {"name": "Personal"}

    await b.change_account(
        AccountChange(account_id=familiar, account_name="Interbank Casa", action="archive")
    )
    assert fake.accounts[familiar]["active"] is False
    assert len(fake.groups) == 3  # archiving keeps the history

    await b.change_account(AccountChange(account_id=card, account_name="Visa", action="delete"))
    assert card not in fake.accounts
    assert [a.name for a in await b.accounts()] == ["Personal"]


async def test_create_monthly_expense_recurrence(client, fake):
    _, familiar, _ = seed(fake)
    fake.add_budget("Vivienda (Familiar)")
    b = book(client)
    rec_id = await b.create_recurring(
        NewRecurring(
            kind="expense",
            description="alquiler",
            amount=Decimal("1500"),
            group="familiar",
            account_id=familiar,
            account_name="Interbank Casa",
            counterparty="Sra. Rosa",
            category="Vivienda",
            day=5,
            first_date=date(2027, 1, 5),
        )
    )
    body = json.loads(next(r for r in fake.writes() if r.url.path.endswith("/recurrences")).content)
    assert body["type"] == "withdrawal" and body["first_date"] == "2027-01-05"
    assert body["repetitions"] == [{"type": "monthly", "moment": "5", "skip": 0, "weekend": 1}]
    tx = body["transactions"][0]
    expense = next(i for i, a in fake.accounts.items() if a["name"] == "Sra. Rosa")
    assert fake.accounts[expense]["type"] == "expense"
    assert (tx["source_id"], tx["destination_id"], tx["amount"]) == (familiar, expense, "1500")
    assert fake.categories[tx["category_id"]]["name"] == "Vivienda"
    assert fake.budgets[tx["budget_id"]]["name"] == "Vivienda (Familiar)"

    [info] = await b.recurrences()
    assert (info.id, info.kind, info.group, info.amount) == (rec_id, "expense", "familiar", 1500)
    assert info.schedule == "mensual, día 5" and info.next_date == date(2027, 1, 5)


async def test_income_recurrence_reuses_revenue_account(client, fake):
    seed(fake)
    payer = fake.add_account("ACME", "0", type="revenue")
    b = book(client)
    await b.create_recurring(
        NewRecurring(
            kind="income",
            description="sueldo",
            amount=Decimal("4000"),
            group="personal",
            account_id="1",
            account_name="BCP",
            counterparty="acme",
            day=28,
            first_date=date(2026, 12, 28),
        )
    )
    [info] = await b.recurrences()
    assert info.kind == "income" and info.account_id == "1" and info.counterparty == "ACME"
    assert sum(a["type"] == "revenue" for a in fake.accounts.values()) == 1
    assert payer in fake.accounts


async def test_change_recurrence(client, fake):
    seed(fake)
    b = book(client)
    rec_id = await b.create_recurring(
        NewRecurring(
            kind="expense",
            description="netflix",
            amount=Decimal("45"),
            group="personal",
            account_id="1",
            account_name="BCP",
            day=10,
            first_date=date(2026, 12, 14),
        )
    )
    change = RecurringChange(recurring_id=rec_id, title="netflix", action="set_amount")
    await b.change_recurring(change.model_copy(update={"amount": Decimal("50")}))
    assert (await b.recurrences())[0].amount == Decimal("50")
    await b.change_recurring(change.model_copy(update={"action": "pause"}))
    assert (await b.recurrences())[0].active is False
    await b.change_recurring(change.model_copy(update={"action": "delete"}))
    assert await b.recurrences() == []


async def test_pause_and_resume_send_the_transaction_along(client, fake):
    """Firefly 6.7 rejects a recurrence update without transactions (422)."""
    seed(fake)
    b = book(client)
    rec_id = await b.create_recurring(
        NewRecurring(
            kind="expense",
            description="gimnasio",
            amount=Decimal("120"),
            group="personal",
            account_id="1",
            account_name="BCP",
            day=3,
            first_date=date(2027, 1, 3),
        )
    )
    tx_id = fake.recurrences[rec_id]["transactions"][0]["id"]
    for action, active in (("pause", False), ("resume", True)):
        await b.change_recurring(
            RecurringChange(recurring_id=rec_id, title="gimnasio", action=action)
        )
        body = json.loads(fake.writes()[-1].content)
        assert body == {"active": active, "transactions": [{"id": tx_id}]}
        assert (await b.recurrences())[0].active is active
    assert fake.recurrences[rec_id]["transactions"][0]["amount"] == "120"


async def test_due_alerts_include_recurring_expenses(client, fake):
    from headless_et.alerts.engine import FireflyDues

    seed(fake)
    await book(client).create_recurring(
        NewRecurring(
            kind="expense",
            description="colegio",
            amount=Decimal("850"),
            group="familiar",
            account_id="2",
            account_name="Interbank Casa",
            day=15,
            first_date=date(2026, 12, 15),
        )
    )
    [due] = await FireflyDues(client).upcoming(TODAY, 3)
    assert (due.name, due.day, due.amount) == (
        "colegio (de Interbank Casa)",
        date(2026, 12, 15),
        "S/ 850.00",
    )
