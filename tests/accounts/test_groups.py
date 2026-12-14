from datetime import date, timedelta
from decimal import Decimal

import pytest

from headless_et.accounts import (
    GroupAccount,
    GroupGuesser,
    InMemoryAccountBook,
    budget_name,
    group_from_notes,
    next_monthly_date,
    normalize_group,
    pick_default,
    split_budget_name,
)
from headless_et.agent.ledger_view import InMemoryLedgerView, LedgerSnapshot, Movement

pytestmark = pytest.mark.anyio
TODAY = date(2026, 12, 13)


@pytest.fixture
def anyio_backend():
    return "asyncio"


def acc(id_, name, group, **kw):
    return GroupAccount(id=id_, name=name, group=group, currency="PEN", balance=Decimal(0), **kw)


ACCOUNTS = [
    acc("1", "BCP", "personal"),
    acc("2", "Visa", "personal", role="ccAsset"),
    acc("3", "Interbank Casa", "familiar"),
    acc("4", "Visa Casa", "familiar", role="ccAsset"),
]


@pytest.mark.parametrize(
    ("notes", "expected"),
    [
        (None, ("personal", False)),
        ("", ("personal", False)),
        ("cuenta sueldo", ("personal", False)),
        ("grupo: familiar", ("familiar", False)),
        ("Mi nota\nGrupo:  Familiar , principal", ("familiar", True)),
        ("grupo: personal, principal", ("personal", True)),
        ("grupo: otro", ("personal", False)),
    ],
)
def test_group_from_notes(notes, expected):
    assert group_from_notes(notes) == expected


def test_budget_names_carry_the_family_group():
    assert budget_name("Supermercado", "familiar") == "Supermercado (Familiar)"
    assert budget_name("Supermercado", "personal") == "Supermercado"
    assert budget_name("Supermercado (Familiar)", "familiar") == "Supermercado (Familiar)"
    assert split_budget_name("Supermercado (familiar)") == ("Supermercado", "familiar")
    assert split_budget_name("Viajes") == ("Viajes", "personal")
    assert normalize_group("Familia") == "familiar" and normalize_group("x") is None


@pytest.mark.parametrize(
    ("day", "not_before", "expected"),
    [
        (20, None, date(2026, 12, 20)),
        (13, None, date(2027, 1, 13)),  # today is not «after today»
        (5, None, date(2027, 1, 5)),
        (31, date(2027, 2, 1), date(2027, 2, 28)),
        (15, date(2027, 3, 1), date(2027, 3, 15)),
    ],
)
def test_next_monthly_date(day, not_before, expected):
    assert next_monthly_date(day, TODAY, not_before=not_before) == expected


def test_default_account_skips_cards_and_honours_preference():
    assert pick_default(ACCOUNTS, "familiar").id == "3"
    assert pick_default(ACCOUNTS, "personal", preferred_id="2").id == "2"
    assert pick_default([ACCOUNTS[0]], "familiar") is None


def mv(desc, account_id, *, cp=None, days_ago=3):
    return Movement(
        id=desc,
        date=TODAY - timedelta(days=days_ago),
        type="withdrawal",
        amount=Decimal(10),
        currency="PEN",
        description=desc,
        counterparty=cp,
        account_id=account_id,
    )


def guesser(movements, accounts=ACCOUNTS):
    view = InMemoryLedgerView(LedgerSnapshot(movements=movements))
    return GroupGuesser(InMemoryAccountBook(accounts), view, today=lambda: TODAY)


async def test_one_group_needs_no_question():
    g = await guesser([], [ACCOUNTS[0], ACCOUNTS[1]]).guess("taxi", None)
    assert (g.group, g.account_id, g.reason) == ("personal", "1", "only_group")


async def test_explicit_group_uses_its_default_account():
    g = await guesser([]).guess("taxi", None, "familiar")
    assert (g.group, g.account_id, g.reason) == ("familiar", "3", "explicit")


async def test_explicit_group_without_accounts_falls_back_with_a_note():
    g = await guesser([], [ACCOUNTS[0]]).guess("taxi", None, "familiar")
    assert g.group == "personal" and g.reason == "fallback" and "familiar" in g.note


async def test_history_picks_the_account_used_for_that_merchant():
    history = [mv("compras", "4", cp="Plaza Vea"), mv("mercado", "4", cp="Plaza Vea")]
    history += [mv("mercado", "3", cp="Plaza Vea"), mv("almuerzo", "1")]
    g = await guesser(history).guess("compras", "PLAZA VEA")
    assert (g.group, g.account_id, g.reason) == ("familiar", "4", "history")
    g = await guesser(history).guess("almuerzo", None)
    assert (g.group, g.account_id) == ("personal", "1")


async def test_mixed_or_unknown_history_asks():
    history = [mv("pizza", "1"), mv("pizza", "3")]
    assert await guesser(history).guess("pizza", None) is None
    assert await guesser(history).guess("regalo", None) is None
