"""The agent loop against a scripted fake of the Claude API (no network)."""

from types import SimpleNamespace as NS

import pytest

from headless_et.agent import FinanceAgent, InMemoryLedgerView
from headless_et.agent.agent import FALLBACK_BETA, UNVERIFIED_ANSWER
from headless_et.agent.evals.fixture import TODAY, snapshot
from headless_et.agent.history import MemoryHistoryStore
from headless_et.agent.tracing import MemoryTracer

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


def text(t):
    return NS(type="text", text=t)


def tool(name, args, id_="tu_1"):
    return NS(type="tool_use", id=id_, name=name, input=args)


def resp(*blocks, stop="end_turn"):
    usage = NS(
        input_tokens=100, output_tokens=20, cache_read_input_tokens=0, cache_creation_input_tokens=0
    )
    return NS(content=list(blocks), stop_reason=stop, model="claude-opus-5-5", usage=usage)


class FakeClaude:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.requests = []
        self.beta = NS(messages=self)

    async def create(self, **kwargs):
        self.requests.append({**kwargs, "messages": list(kwargs["messages"])})
        return self.responses.pop(0)


def make_agent(client, history=None, tracer=None):
    return FinanceAgent(
        client=client,
        view=InMemoryLedgerView(snapshot()),
        history=history or MemoryHistoryStore(),
        tracer=tracer or MemoryTracer(),
        today=lambda: TODAY,
    )


async def test_answers_with_figures_from_tools():
    claude = FakeClaude(
        resp(
            tool(
                "aggregate", {"period": "this_month", "filters": {"categories": ["restaurantes"]}}
            ),
            stop="tool_use",
        ),
        resp(text("Este mes llevas S/ 230.00 en restaurantes, en 2 salidas.")),
    )
    tracer = MemoryTracer()
    reply = await make_agent(claude, tracer=tracer).answer(
        chat_id=1, text="¿cuánto gasté en restaurantes este mes?"
    )
    assert reply.text == "Este mes llevas S/ 230.00 en restaurantes, en 2 salidas."
    assert reply.grounded and not reply.corrected
    assert [c["name"] for c in reply.tool_calls] == ["aggregate"]

    first = claude.requests[0]
    assert first["model"] == "claude-opus-5-5"
    assert first["thinking"] == {"type": "adaptive"}
    assert first["betas"] == [FALLBACK_BETA] and first["fallbacks"] == "default"
    assert first["messages"][0]["content"].startswith("[Hoy: 2026-12-13 (domingo)")
    tool_result = claude.requests[1]["messages"][-1]["content"][0]
    assert tool_result["tool_use_id"] == "tu_1" and "S/ 230.00" in tool_result["content"]

    kinds = [r["kind"] for r in tracer.records]
    assert kinds == ["llm_call", "tool", "llm_call", "grounding", "turn"]
    assert tracer.records[-1]["usage"]["input_tokens"] == 200


async def test_invented_figure_gets_one_correction():
    claude = FakeClaude(
        resp(tool("aggregate", {"period": "this_month"}), stop="tool_use"),
        resp(text("Llevas S/ 3,512.05 y a fin de mes serán unos S/ 7,000.")),
        resp(text("Llevas S/ 3,512.05 en gastos este mes.")),
    )
    reply = await make_agent(claude).answer(chat_id=1, text="¿cuánto llevo gastado?")
    assert reply.corrected and reply.grounded
    assert reply.text == "Llevas S/ 3,512.05 en gastos este mes."
    nudge = claude.requests[2]["messages"][-1]["content"]
    assert "Control automático" in nudge and "S/ 7,000" in nudge


async def test_second_invented_figure_is_never_sent():
    claude = FakeClaude(
        resp(text("Gastaste S/ 999.99.")),
        resp(text("Gastaste S/ 888.88.")),
    )
    reply = await make_agent(claude).answer(chat_id=1, text="¿cuánto gasté?")
    assert reply.text == UNVERIFIED_ANSWER and not reply.grounded


async def test_tool_errors_go_back_to_the_model():
    claude = FakeClaude(
        resp(
            tool(
                "project",
                {"until": "2027-03", "planned": [{"description": "viaje", "amount": "3000"}]},
            ),
            stop="tool_use",
        ),
        resp(text("¿Cuánto crees que costará el viaje?")),
    )
    reply = await make_agent(claude).answer(chat_id=1, text="¿me alcanza para viajar en marzo?")
    result = claude.requests[1]["messages"][-1]["content"][0]
    assert result["is_error"] is True and "no aparece" in result["content"]
    assert reply.text == "¿Cuánto crees que costará el viaje?"


async def test_parallel_tool_calls_return_in_one_message():
    claude = FakeClaude(
        resp(
            tool("aggregate", {"start": "2026-11-01", "end": "2026-11-30"}, "a"),
            tool("aggregate", {"start": "2026-10-01", "end": "2026-10-31"}, "b"),
            stop="tool_use",
        ),
        resp(text("Noviembre: S/ 4,425.75. Octubre: S/ 3,079.35.")),
    )
    reply = await make_agent(claude).answer(chat_id=1, text="¿nov vs oct?")
    results = claude.requests[1]["messages"][-1]["content"]
    assert [r["tool_use_id"] for r in results] == ["a", "b"]
    assert reply.grounded


async def test_propose_expense_goes_through_the_callback():
    proposed = []

    async def propose(p):
        proposed.append(p)
        return "borrador enviado"

    claude = FakeClaude(
        resp(
            tool(
                "propose_expense",
                {"description": "estacionamiento", "amount": "45", "date": "2026-12-12"},
            ),
            stop="tool_use",
        ),
        resp(text("Te dejé el borrador de S/ 45.00 para que lo confirmes.")),
    )
    reply = await make_agent(claude).answer(
        chat_id=1, text="ayer pagué 45 de estacionamiento", propose=propose
    )
    assert reply.proposals == 1 and proposed[0].currency == "PEN"


async def test_history_is_text_only_and_grounds_follow_ups():
    history = MemoryHistoryStore()
    agent = make_agent(
        FakeClaude(
            resp(tool("aggregate", {"period": "this_month"}), stop="tool_use"),
            resp(text("Llevas S/ 3,512.05.")),
            # Follow-up quotes the earlier, already verified figure.
            resp(text("Sí, los S/ 3,512.05 de antes incluyen el alquiler.")),
        ),
        history=history,
    )
    await agent.answer(chat_id=7, text="¿cuánto llevo?")
    reply = await agent.answer(chat_id=7, text="¿incluye el alquiler?")
    assert reply.grounded
    turns = history.turns[7]
    assert [t["role"] for t in turns] == ["user", "assistant", "user", "assistant"]
    assert all(isinstance(t["text"], str) for t in turns)


async def test_refusal_and_iteration_cap():
    reply = await make_agent(FakeClaude(resp(stop="refusal"))).answer(chat_id=1, text="x")
    assert "Prefiero no" in reply.text

    loop = [
        resp(tool("aggregate", {"period": "today"}, f"t{i}"), stop="tool_use") for i in range(8)
    ]
    reply = await make_agent(FakeClaude(*loop)).answer(chat_id=1, text="x")
    assert reply.iterations == 8 and "demasiados pasos" in reply.text


# ------------------------------------------------------------------ budgets


def budget_agent(client, budgets):
    return FinanceAgent(
        client=client,
        view=InMemoryLedgerView(snapshot()),
        history=MemoryHistoryStore(),
        tracer=MemoryTracer(),
        today=lambda: TODAY,
        budgets=budgets,
    )


async def test_budget_status_tool_reports_code_computed_figures():
    import json
    from datetime import date
    from decimal import Decimal

    from headless_et.budgets import BudgetPlan, InMemoryBudgets

    plan = BudgetPlan(
        "7", "Restaurantes", Decimal("300"), "PEN", date(2026, 12, 1), date(2026, 12, 31)
    )
    claude = FakeClaude(
        resp(tool("budget_status", {}), stop="tool_use"),
        resp(text("Vas bien.")),
    )
    await budget_agent(claude, InMemoryBudgets([plan])).answer(chat_id=1, text="¿cómo voy?")
    result = json.loads(claude.requests[1]["messages"][-1]["content"][0]["content"])
    [status] = result["budgets"]
    assert status["budget"] == "Restaurantes" and status["amount"] == "S/ 300.00"
    assert status["spent"] == "S/ 230.00"  # December restaurants in the fixture
    assert result["month"] == "2026-12"


async def test_propose_budget_needs_an_amount_the_user_wrote():
    from headless_et.budgets import InMemoryBudgets

    proposed = []

    async def propose_budget(p):
        proposed.append(p)
        return "borrador enviado"

    claude = FakeClaude(
        resp(tool("propose_budget", {"name": "Restaurantes", "amount": "750"}), stop="tool_use"),
        resp(
            tool("propose_budget", {"name": "Restaurantes", "amount": "800"}, "tu_2"),
            stop="tool_use",
        ),
        resp(text("Te dejé el borrador.")),
    )
    reply = await budget_agent(claude, InMemoryBudgets()).answer(
        chat_id=1, text="ponme 800 al mes para restaurantes", propose_budget=propose_budget
    )
    assert reply.tool_calls[0]["is_error"] and not reply.tool_calls[1]["is_error"]
    assert [(p.name, str(p.amount), p.currency) for p in proposed] == [
        ("Restaurantes", "800", "PEN")
    ]
