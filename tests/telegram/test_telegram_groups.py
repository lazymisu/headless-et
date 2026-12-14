"""Personal and family accounts in the Telegram flow."""

from datetime import date, timedelta
from decimal import Decimal

from test_telegram_flow import make_env, tap, text_msg

from headless_et.accounts import (
    AccountChange,
    GroupAccount,
    GroupGuesser,
    InMemoryAccountBook,
    NewRecurring,
    RecurringChange,
)
from headless_et.agent import AgentReply
from headless_et.agent.ledger_view import InMemoryLedgerView, LedgerSnapshot, Movement
from headless_et.agent.tools import ProposedAction, ProposedBudget
from headless_et.budgets import BudgetPlan, InMemoryBudgets, RuleCategorizer
from headless_et.telegram.ledger import to_new_transaction

TODAY = date(2026, 12, 13)


def acc(id_, name, group, **kw):
    return GroupAccount(id=id_, name=name, group=group, currency="PEN", balance=Decimal(0), **kw)


def accounts():
    return [acc("1", "BCP", "personal"), acc("3", "Interbank Casa", "familiar")]


def env(movements=(), agent=None, budgets=None, book=None, categorizer=None):
    book = book or InMemoryAccountBook(accounts())
    view = InMemoryLedgerView(LedgerSnapshot(movements=list(movements)))
    groups = GroupGuesser(book, view, today=lambda: TODAY)
    post, bot, ledger = make_env(
        agent, groups=groups, book=book, budgets=budgets, categorizer=categorizer
    )
    return post, bot, ledger, book


def buttons(message):
    return [b for row in message["reply_markup"]["inline_keyboard"] for b in row]


def test_unknown_group_is_asked_with_buttons_and_one_tap_registers():
    post, bot, ledger, _ = env()
    post(text_msg("regalo 80"))
    draft = bot.sent[-1]
    assert "Grupo: ¿personal o familiar? Elige abajo." in draft["text"]
    labels = [b["text"] for b in buttons(draft)]
    assert labels == ["👤 Personal", "👨‍👩‍👧 Familiar", "✖️ Cancelar"]
    post(tap(buttons(draft)[1]["callback_data"]))
    [(_, written)] = ledger.written.values()
    assert (written.group, written.account_id) == ("familiar", "3")
    assert to_new_transaction(written, source_account_id="1").source_id == "3"
    assert "Grupo: 👨‍👩‍👧 Familiar · cuenta Interbank Casa" in bot.edits[-1]["text"]


def test_group_named_in_the_message():
    post, bot, _, _ = env()
    post(text_msg("supermercado 200 familiar"))
    draft = bot.sent[-1]
    assert "Gasto: supermercado" in draft["text"]
    assert "Grupo: 👨‍👩‍👧 Familiar" in draft["text"]
    labels = [b["text"] for b in buttons(draft)]
    assert labels == ["✅ Registrar", "✖️ Cancelar", "Cambiar a 👤 Personal"]


def test_history_decides_and_the_group_can_be_changed_before_confirming():
    history = [
        Movement(
            id=str(i),
            date=TODAY - timedelta(days=i),
            type="withdrawal",
            amount=Decimal(150),
            currency="PEN",
            description="mercado",
            account_id="3",
        )
        for i in range(1, 4)
    ]
    plans = [
        BudgetPlan(
            "5", "Supermercado", Decimal(400), "PEN", TODAY.replace(day=1), date(2026, 12, 31)
        ),
        BudgetPlan(
            "6",
            "Supermercado (Familiar)",
            Decimal(900),
            "PEN",
            TODAY.replace(day=1),
            date(2026, 12, 31),
        ),
    ]
    budgets = InMemoryBudgets(plans)
    categorizer = RuleCategorizer(budgets=budgets, today=lambda: TODAY)
    post, bot, ledger, _ = env(history, budgets=budgets, categorizer=categorizer)
    post(text_msg("mercado 120"))
    draft = bot.sent[-1]
    assert "Categoría: Supermercado (presupuesto Supermercado (Familiar))" in draft["text"]
    assert "Grupo: 👨‍👩‍👧 Familiar" in draft["text"]

    post(tap(buttons(draft)[2]["callback_data"]))  # Cambiar a Personal
    assert "Categoría: Supermercado (presupuesto Supermercado)" in bot.edits[-1]["text"]
    assert "Grupo: 👤 Personal · cuenta BCP" in bot.edits[-1]["text"]
    assert ledger.written == {}  # changing the group writes nothing

    post(tap(buttons(bot.edits[-1])[0]["callback_data"], cq_id="cq2"))
    [(_, written)] = ledger.written.values()
    assert (written.group, written.account_id, written.budget) == ("personal", "1", "Supermercado")


def test_single_group_ledger_looks_like_before():
    post, bot, _, _ = env(book=InMemoryAccountBook([acc("1", "BCP", "personal")]))
    post(text_msg("taxi 18"))
    labels = [b["text"] for b in buttons(bot.sent[-1])]
    assert labels == ["✅ Registrar", "✖️ Cancelar"]
    assert "Grupo: 👤 Personal · cuenta BCP" in bot.sent[-1]["text"]


class ActionAgent:
    def __init__(self, *specs):
        self.specs = specs

    async def answer(
        self, *, chat_id, text, propose=None, propose_budget=None, propose_action=None
    ):
        for spec in self.specs:
            if isinstance(spec, ProposedBudget):
                await propose_budget(spec)
            else:
                await propose_action(ProposedAction(spec))
        return AgentReply(text="Te lo dejé para confirmar.", trace_id="t")


RENT = NewRecurring(
    kind="expense",
    description="alquiler",
    amount=Decimal("1500"),
    group="familiar",
    account_id="3",
    account_name="Interbank Casa",
    day=5,
    first_date=date(2027, 1, 5),
)


def test_recurring_needs_confirmation_and_can_be_changed():
    book = InMemoryAccountBook(accounts())
    post, bot, _, _ = env(agent=ActionAgent(RENT), book=book)
    post(text_msg("el alquiler de 1500 se paga el 5 de la cuenta familiar"))
    draft = next(m for m in bot.sent if m["reply_markup"])
    assert draft["text"].startswith("¿Lo guardo?") and "Gasto recurrente: alquiler" in draft["text"]
    assert book._recurrences == []
    post(tap(buttons(draft)[0]["callback_data"]))
    assert bot.edits[-1]["text"].startswith("Creé el recurrente ✅")
    [rec] = book._recurrences
    assert (rec.group, rec.amount) == ("familiar", Decimal("1500"))
    # A second tap finds nothing.
    post(tap(buttons(draft)[0]["callback_data"], cq_id="cq2"))
    assert "expiró" in bot.edits[-1]["text"]

    change = RecurringChange(recurring_id=rec.id, title="alquiler", action="pause")
    post2, bot2, _, _ = env(agent=ActionAgent(change), book=book)
    post2(text_msg("pausa el alquiler"))
    draft = next(m for m in bot2.sent if m["reply_markup"])
    post2(tap(buttons(draft)[1]["callback_data"]))  # Cancelar
    assert bot2.edits[-1]["text"] == "Descartado. No cambié nada."
    assert book._recurrences[0].active


def test_account_order_becomes_account_drafts_not_an_expense():
    """The real bug: «borra las 2 cuentas…» became an expense of S/ 2.00."""
    book = InMemoryAccountBook(accounts())
    rename = AccountChange(account_id="1", account_name="BCP", action="rename", new_name="Personal")
    archive = AccountChange(account_id="3", account_name="Interbank Casa", action="archive")
    post, bot, ledger, _ = env(agent=ActionAgent(rename, archive), book=book)
    post(text_msg("borra las 2 cuentas actuales y crea dos nuevas llamadas Personal y Familiar"))
    drafts = [m for m in bot.sent if m["reply_markup"]]
    assert [d["text"].startswith("¿Lo guardo?") for d in drafts] == [True, True]
    assert "BCP → Personal" in drafts[0]["text"]
    assert all("¿Registro este gasto?" not in m["text"] for m in bot.sent)
    post(tap(buttons(drafts[0])[0]["callback_data"]))
    assert bot.edits[-1]["text"].startswith("Renombré la cuenta ✅")
    post(tap(buttons(drafts[1])[0]["callback_data"], cq_id="cq2"))
    assert bot.edits[-1]["text"].startswith("Archivé la cuenta ✅")
    assert [a.name for a in book._accounts] == ["Personal"]
    assert ledger.written == {}


def test_failed_action_can_be_retried():
    class Flaky(InMemoryAccountBook):
        fails = 1

        async def create_recurring(self, spec):
            if self.fails:
                self.fails -= 1
                raise RuntimeError("firefly down")
            return await super().create_recurring(spec)

    book = Flaky(accounts())
    post, bot, _, _ = env(agent=ActionAgent(RENT), book=book)
    post(text_msg("el alquiler de 1500 se paga el 5"))
    data = buttons(next(m for m in bot.sent if m["reply_markup"]))[0]["callback_data"]
    post(tap(data))
    assert "No pude guardarlo" in bot.edits[-1]["text"]
    post(tap(data, cq_id="cq2"))
    assert bot.edits[-1]["text"].startswith("Creé el recurrente")


def test_family_budget_gets_the_group_suffix():
    budgets = InMemoryBudgets([])
    agent = ActionAgent(ProposedBudget("Supermercado", Decimal("900"), "PEN", "familiar"))
    post, bot, _, _ = env(agent=agent, budgets=budgets)
    post(text_msg("¿me pones 900 al mes para el súper de la casa?"))
    draft = next(m for m in bot.sent if m["reply_markup"])
    assert "Presupuesto: Supermercado (Familiar)" in draft["text"]
    post(tap(buttons(draft)[0]["callback_data"]))
    assert [p.name for p in budgets._plans] == ["Supermercado (Familiar)"]
