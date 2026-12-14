"""The conversational finance agent: Claude with tool use over the ledger primitives.

The model decides which questions to ask the ledger and how to explain the answer; the code does
every calculation. Before an answer goes out, :func:`ungrounded_numbers` checks that each figure
in it came from a tool result or from the user. The model gets one chance to fix an answer that
fails the check; if it fails again, the user gets a safe message instead of an invented number.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

import anthropic

from headless_et.accounts import AccountBook
from headless_et.agent.history import HistoryStore
from headless_et.agent.ledger_view import LedgerView
from headless_et.agent.numbers import number_values, ungrounded_numbers
from headless_et.agent.prompt import SYSTEM_PROMPT
from headless_et.agent.tools import (
    TOOLS,
    ActionProposer,
    BudgetProposer,
    Proposer,
    ToolError,
    TurnContext,
    run_tool,
)
from headless_et.agent.tracing import Stopwatch, Tracer, preview, usage_dict
from headless_et.budgets.plans import BudgetSource

log = logging.getLogger(__name__)

DEFAULT_MODEL = "claude-opus-5-5"
FALLBACK_BETA = "server-side-fallback-2026-07-01"
_WEEKDAYS = ["lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo"]
_STAMP_RE = re.compile(r"^\[Hoy: [^\]]*\]\n")

UNVERIFIED_ANSWER = (
    "No pude verificar todas las cifras de mi respuesta contra tu libro, así que prefiero no "
    "dártela a medias. ¿Me lo preguntas de otra forma o con un periodo más concreto?"
)
TOO_LONG_ANSWER = (
    "Esta consulta me tomó demasiados pasos y no llegué a una respuesta confiable. "
    "¿Puedes acotarla (un periodo o una categoría)?"
)
REFUSAL_ANSWER = "Prefiero no responder eso. Pregúntame por tus gastos, ingresos o saldos."


class AgentError(Exception):
    """The model could not be reached. The caller should apologise and let the user retry."""


@dataclass
class AgentReply:
    text: str
    trace_id: str
    grounded: bool = True
    corrected: bool = False
    proposals: int = 0
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    iterations: int = 0
    usage: dict[str, int] = field(default_factory=dict)


class FinanceAgent:
    def __init__(
        self,
        *,
        client: anthropic.AsyncAnthropic,
        view: LedgerView,
        history: HistoryStore,
        tracer: Tracer,
        model: str = DEFAULT_MODEL,
        effort: str = "medium",
        max_tokens: int = 16000,
        max_iterations: int = 8,
        use_fallbacks: bool = True,
        timezone: str = "America/Lima",
        default_currency: str = "PEN",
        today: Callable[[], date] | None = None,
        budgets: BudgetSource | None = None,
        book: AccountBook | None = None,
    ) -> None:
        self._book = book
        self._client = client
        self._budgets = budgets
        self._view = view
        self._history = history
        self._tracer = tracer
        self._model = model
        self._effort = effort
        self._max_tokens = max_tokens
        self._max_iterations = max_iterations
        self._use_fallbacks = use_fallbacks
        self._tz = timezone
        self._currency = default_currency
        zone = ZoneInfo(timezone)
        self._today = today or (lambda: datetime.now(zone).date())

    # ------------------------------------------------------------------ api

    async def _create(self, messages: list[dict[str, Any]]) -> Any:
        kwargs: dict[str, Any] = {
            "model": self._model,
            "max_tokens": self._max_tokens,
            "system": [
                {"type": "text", "text": SYSTEM_PROMPT, "cache_control": {"type": "ephemeral"}}
            ],
            "tools": TOOLS,
            "messages": messages,
            "thinking": {"type": "adaptive"},
            "output_config": {"effort": self._effort},
            # Caches the growing conversation between the loop's iterations.
            "cache_control": {"type": "ephemeral"},
        }
        if self._use_fallbacks:
            # On a policy decline, the API re-runs the request on its default fallback model.
            kwargs["betas"] = [FALLBACK_BETA]
            kwargs["fallbacks"] = "default"
        try:
            return await self._client.beta.messages.create(**kwargs)
        except anthropic.APIConnectionError as exc:
            raise AgentError(f"no connection to the Claude API: {exc}") from exc
        except anthropic.RateLimitError as exc:
            raise AgentError("Claude API rate limit") from exc
        except anthropic.APIStatusError as exc:
            raise AgentError(f"Claude API error {exc.status_code}: {exc.message}") from exc

    # ------------------------------------------------------------------ tools

    async def _run_tools(
        self, blocks: list[Any], ctx: TurnContext, trace_id: str, reply: AgentReply
    ) -> list[dict[str, Any]]:
        async def one(block: Any) -> dict[str, Any]:
            watch = Stopwatch()
            raw = block.input if isinstance(block.input, dict) else {}
            try:
                content, is_error = await run_tool(block.name, raw, self._view, ctx), False
            except ToolError as exc:
                content, is_error = f"Error: {exc}", True
            except Exception as exc:
                log.exception("tool %s failed", block.name)
                content, is_error = (
                    f"Error: no pude consultar el libro ({type(exc).__name__})",
                    True,
                )
            call = {"name": block.name, "input": raw, "is_error": is_error, "ms": watch.ms()}
            reply.tool_calls.append(call)
            self._tracer.emit("tool", trace_id, **call, result=preview(content))
            result: dict[str, Any] = {
                "type": "tool_result",
                "tool_use_id": block.id,
                "content": content,
            }
            if is_error:
                result["is_error"] = True
            return result

        # All results go back in one user message, in the order of the calls.
        return list(await asyncio.gather(*(one(b) for b in blocks)))

    # ------------------------------------------------------------------ turn

    async def answer(
        self,
        *,
        chat_id: int,
        text: str,
        propose: Proposer | None = None,
        propose_budget: BudgetProposer | None = None,
        propose_action: ActionProposer | None = None,
    ) -> AgentReply:
        today = self._today()
        stamped = (
            f"[Hoy: {today.isoformat()} ({_WEEKDAYS[today.weekday()]}), zona {self._tz}]\n{text}"
        )
        past = await self._history.load(chat_id)
        messages: list[dict[str, Any]] = [{"role": t["role"], "content": t["text"]} for t in past]
        messages.append({"role": "user", "content": stamped})

        user_texts = [_STAMP_RE.sub("", t["text"]) for t in past if t["role"] == "user"] + [text]
        allowed: set[Decimal] = set()
        for t in user_texts:
            allowed |= number_values(t)
        for t in past:
            if t["role"] == "assistant":
                allowed |= number_values(t["text"])

        ctx = TurnContext(
            today=today,
            default_currency=self._currency,
            user_texts=user_texts,
            propose=propose,
            budgets=self._budgets,
            propose_budget=propose_budget,
            book=self._book,
            propose_action=propose_action,
        )
        trace_id = self._tracer.new_trace_id()
        reply = AgentReply(text="", trace_id=trace_id)
        totals: dict[str, int] = {}
        served: set[str] = set()
        turn_watch = Stopwatch()
        final: str | None = None

        for iteration in range(1, self._max_iterations + 1):
            reply.iterations = iteration
            watch = Stopwatch()
            resp = await self._create(messages)
            usage = usage_dict(resp.usage)
            for k, v in usage.items():
                totals[k] = totals.get(k, 0) + v
            served.add(resp.model)
            tool_uses = [b for b in resp.content if b.type == "tool_use"]
            self._tracer.emit(
                "llm_call",
                trace_id,
                chat_id=chat_id,
                iteration=iteration,
                requested_model=self._model,
                model=resp.model,
                effort=self._effort,
                stop_reason=resp.stop_reason,
                latency_ms=watch.ms(),
                usage=usage,
                fallback=any(b.type == "fallback" for b in resp.content),
                tool_uses=[{"name": b.name, "input": b.input} for b in tool_uses],
                text=preview("".join(b.text for b in resp.content if b.type == "text")),
            )
            messages.append({"role": "assistant", "content": resp.content})

            if resp.stop_reason == "tool_use" and tool_uses:
                messages.append(
                    {
                        "role": "user",
                        "content": await self._run_tools(tool_uses, ctx, trace_id, reply),
                    }
                )
                continue
            if resp.stop_reason == "refusal":
                final = REFUSAL_ANSWER
                break
            if resp.stop_reason == "max_tokens":
                final = TOO_LONG_ANSWER
                break

            candidate = "\n".join(b.text for b in resp.content if b.type == "text").strip()
            grounding = set(allowed)
            for r in ctx.results:
                grounding |= number_values(r)
            bad = ungrounded_numbers(candidate, grounding, today=today)
            self._tracer.emit("grounding", trace_id, ok=not bad, ungrounded=bad)
            if not bad:
                final = candidate
                break
            if reply.corrected:
                reply.grounded = False
                final = UNVERIFIED_ANSWER
                break
            reply.corrected = True
            messages.append(
                {
                    "role": "user",
                    "content": (
                        "[Control automático, no lo escribió la persona] Tu respuesta tiene "
                        "cifras que no salen de ninguna herramienta ni del usuario: "
                        f"{', '.join(bad)}. "
                        "Obtén esas cifras con las herramientas o quítalas, y escribe de nuevo la "
                        "respuesta completa para la persona."
                    ),
                }
            )
        if final is None:
            final = TOO_LONG_ANSWER

        reply.text = final
        reply.proposals = ctx.proposals
        reply.usage = totals
        self._tracer.emit(
            "turn",
            trace_id,
            chat_id=chat_id,
            question=text,
            answer=final,
            grounded=reply.grounded,
            corrected=reply.corrected,
            iterations=reply.iterations,
            proposals=ctx.proposals,
            tools=[c["name"] for c in reply.tool_calls],
            models=sorted(served),
            usage=totals,
            latency_ms=turn_watch.ms(),
        )
        if final:
            await self._history.append(chat_id, stamped, final)
        return reply
