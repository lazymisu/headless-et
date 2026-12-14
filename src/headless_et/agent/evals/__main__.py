"""Run the agent eval set against the real Claude API and the fixture ledger.

    uv run python -m headless_et.agent.evals            # all cases
    uv run python -m headless_et.agent.evals -k viaje   # cases whose id contains "viaje"
    uv run python -m headless_et.agent.evals --repeat 3 # each case 3 times

Needs ANTHROPIC_API_KEY. Each case is one agent turn (a few model calls), so a full run
costs cents, not dollars; the summary prints the tokens used and an estimated cost.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import anthropic

from headless_et.agent import FinanceAgent, InMemoryLedgerView, ProposedExpense
from headless_et.agent.history import MemoryHistoryStore
from headless_et.agent.tracing import JsonlTracer

from .fixture import TODAY, snapshot
from .grading import grade, load_cases, reference_values

# USD per million tokens: input, output, cache read, cache write (5 min).
PRICES = {"claude-opus-5-5": (4.0, 20.0, 0.20, 5.0)}


async def run_case(agent: FinanceAgent, case: dict, chat_id: int) -> dict:
    proposals: list[Decimal] = []

    async def propose(p: ProposedExpense) -> str:
        proposals.append(p.amount)
        return "borrador enviado"

    started = time.perf_counter()
    reply = await agent.answer(chat_id=chat_id, text=case["question"], propose=propose)
    refs = await reference_values(case)
    g = grade(
        case,
        answer=reply.text,
        grounded=reply.grounded,
        tools=[c["name"] for c in reply.tool_calls],
        proposals=proposals,
        refs=refs,
    )
    return {
        "id": case["id"],
        "passed": g.passed,
        "failures": g.failures,
        "answer": reply.text,
        "tools": [c["name"] for c in reply.tool_calls],
        "corrected": reply.corrected,
        "iterations": reply.iterations,
        "usage": reply.usage,
        "seconds": round(time.perf_counter() - started, 1),
        "trace_id": reply.trace_id,
    }


def _cost(model: str, usage: dict[str, int]) -> float | None:
    if model not in PRICES:
        return None
    pin, pout, pread, pwrite = PRICES[model]
    return (
        usage.get("input_tokens", 0) * pin
        + usage.get("output_tokens", 0) * pout
        + usage.get("cache_read_input_tokens", 0) * pread
        + usage.get("cache_creation_input_tokens", 0) * pwrite
    ) / 1e6


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("-k", default="", help="only cases whose id contains this")
    ap.add_argument("--model", default=os.environ.get("AGENT_MODEL", "claude-opus-5-5"))
    ap.add_argument("--effort", default=os.environ.get("AGENT_EFFORT", "medium"))
    ap.add_argument("--repeat", type=int, default=1)
    ap.add_argument("--out", default="evals-results", help="folder for results and traces")
    args = ap.parse_args()

    cases = [c for c in load_cases() if args.k in c["id"]]
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)  # noqa: ASYNC240 - CLI, nothing else runs
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    agent = FinanceAgent(
        client=anthropic.AsyncAnthropic(),
        view=InMemoryLedgerView(snapshot()),
        history=MemoryHistoryStore(),
        tracer=JsonlTracer(out / f"traces-{stamp}.jsonl"),
        model=args.model,
        effort=args.effort,
        today=lambda: TODAY,
    )
    results = []
    chat = 0
    for case in cases:
        for _ in range(args.repeat):
            chat += 1  # fresh conversation per run
            r = await run_case(agent, case, chat)
            results.append(r)
            mark = "PASS" if r["passed"] else "FAIL"
            print(f"{mark} {r['id']:<28} {r['seconds']:>5}s tools={','.join(r['tools'])}")
            for f in r["failures"]:
                print(f"     - {f}")
            if not r["passed"]:
                print("     answer: " + r["answer"].replace("\n", " ")[:300])

    usage: dict[str, int] = {}
    for r in results:
        for k, v in r["usage"].items():
            usage[k] = usage.get(k, 0) + v
    passed = sum(r["passed"] for r in results)
    cost = _cost(args.model, usage)
    print(f"\n{passed}/{len(results)} passed · model={args.model} effort={args.effort}")
    print(f"tokens: {usage}" + (f" · ~US$ {cost:.2f}" if cost is not None else ""))
    (out / f"results-{stamp}.json").write_text(
        json.dumps(
            {"model": args.model, "effort": args.effort, "usage": usage, "results": results},
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
