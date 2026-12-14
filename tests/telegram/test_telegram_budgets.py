"""Suggested categories in drafts, and budgets proposed by the agent."""

from datetime import date
from decimal import Decimal

from test_telegram_flow import make_env, tap, text_msg

from headless_et.agent import AgentReply
from headless_et.agent.tools import ProposedBudget
from headless_et.budgets import BudgetPlan, InMemoryBudgets, RuleCategorizer
from headless_et.telegram.ledger import to_new_transaction

PLAN = BudgetPlan("7", "Restaurantes", Decimal("600"), "PEN", date(2026, 12, 1), date(2026, 12, 31))


def test_draft_shows_and_writes_the_suggested_category():
    categorizer = RuleCategorizer(budgets=InMemoryBudgets([PLAN]), today=lambda: date(2026, 12, 13))
    post, bot, ledger = make_env(categorizer=categorizer)
    post(text_msg("almuerzo 25.50"))
    assert "Categoría: Restaurantes (presupuesto Restaurantes)" in bot.sent[-1]["text"]
    post(tap(bot.sent[-1]["reply_markup"]["inline_keyboard"][0][0]["callback_data"]))
    [(_, draft)] = ledger.written.values()
    tx = to_new_transaction(draft, source_account_id="1")
    payload = tx.to_split_payload()
    assert payload["category_name"] == "Restaurantes"
    assert payload["budget_name"] == "Restaurantes"


def test_uncategorized_draft_has_no_category_line():
    post, bot, _ = make_env(categorizer=RuleCategorizer(today=lambda: date(2026, 12, 13)))
    post(text_msg("regalo 80"))
    assert "Categoría" not in bot.sent[-1]["text"]


class BudgetAgent:
    def __init__(self, amount="800"):
        self.amount = amount

    async def answer(self, *, chat_id, text, propose=None, propose_budget=None):
        assert propose_budget is not None
        await propose_budget(ProposedBudget("Restaurantes", Decimal(self.amount), "PEN"))
        return AgentReply(text="Te dejé el presupuesto para confirmar.", trace_id="t")


def test_budget_proposal_needs_confirmation():
    budgets = InMemoryBudgets([PLAN])
    post, bot, _ = make_env(BudgetAgent(), budgets=budgets)
    post(text_msg("¿me pones 800 al mes para restaurantes?"))
    draft = next(m for m in bot.sent if m["reply_markup"])
    assert "Monto mensual: S/ 800.00" in draft["text"] and "Antes: S/ 600.00" in draft["text"]
    assert budgets._plans[0].amount == Decimal("600")  # nothing written yet

    post(tap(draft["reply_markup"]["inline_keyboard"][0][0]["callback_data"]))
    assert bot.edits[-1]["text"].startswith("Actualicé el presupuesto ✅ (#7)")
    assert budgets._plans[0].amount == Decimal("800")

    # A second tap finds no draft.
    post(tap(draft["reply_markup"]["inline_keyboard"][0][0]["callback_data"], cq_id="cq2"))
    assert "expiró" in bot.edits[-1]["text"]


def test_budget_proposal_can_be_cancelled():
    budgets = InMemoryBudgets([PLAN])
    post, bot, _ = make_env(BudgetAgent(), budgets=budgets)
    post(text_msg("¿me pones 800 al mes para restaurantes?"))
    draft = next(m for m in bot.sent if m["reply_markup"])
    post(tap(draft["reply_markup"]["inline_keyboard"][0][1]["callback_data"]))
    assert bot.edits[-1]["text"] == "Presupuesto descartado. No cambié nada."
    assert budgets._plans[0].amount == Decimal("600")


def test_failed_budget_write_can_be_retried():
    class Flaky(InMemoryBudgets):
        fails = 1

        async def set_monthly(self, *args):
            if self.fails:
                self.fails -= 1
                raise RuntimeError("firefly down")
            return await super().set_monthly(*args)

    budgets = Flaky([PLAN])
    post, bot, _ = make_env(BudgetAgent(), budgets=budgets)
    post(text_msg("¿me pones 800 al mes para restaurantes?"))
    data = next(m for m in bot.sent if m["reply_markup"])["reply_markup"]["inline_keyboard"][0][0][
        "callback_data"
    ]
    post(tap(data))
    assert "No pude guardar" in bot.edits[-1]["text"]
    post(tap(data, cq_id="cq2"))
    assert bot.edits[-1]["text"].startswith("Actualicé")
