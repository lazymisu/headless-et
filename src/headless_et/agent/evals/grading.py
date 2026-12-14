"""Deterministic grading of agent answers against the fixture ledger.

Expected figures are not typed by hand: each case names a reference query, the code runs it on
the fixture with the same primitives the agent uses, and the answer must contain that value.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any

from headless_et.agent.ledger_view import InMemoryLedgerView
from headless_et.agent.numbers import extract_numbers, number_values
from headless_et.agent.tools import TurnContext, run_tool

from .fixture import TODAY, snapshot

CASES_PATH = Path(__file__).with_name("cases.json")


def load_cases() -> list[dict[str, Any]]:
    return json.loads(CASES_PATH.read_text(encoding="utf-8"))


def _dig(data: Any, path: str) -> Any:
    for part in path.split("."):
        data = data[int(part)] if isinstance(data, list) else data[part]
    return data


async def reference_values(case: dict[str, Any]) -> dict[str, set[Decimal]]:
    """Run each reference query on the fixture and return the values the answer must quote."""
    view = InMemoryLedgerView(snapshot())
    out: dict[str, set[Decimal]] = {}
    for ref in case.get("reference", []):
        ctx = TurnContext(today=TODAY, default_currency="PEN", user_texts=[case["question"]])
        result = json.loads(await run_tool(ref["tool"], ref["args"], view, ctx))
        out[ref["name"]] = number_values(str(_dig(result, ref["path"])))
    return out


@dataclass
class Grade:
    passed: bool
    failures: list[str] = field(default_factory=list)


def grade(
    case: dict[str, Any],
    *,
    answer: str,
    grounded: bool,
    tools: list[str],
    proposals: list[Decimal],
    refs: dict[str, set[Decimal]],
) -> Grade:
    failures: list[str] = []
    if not grounded:
        failures.append("respuesta con cifras no verificadas")
    in_answer: set[Decimal] = set()
    for token in extract_numbers(answer):
        in_answer |= token.values

    for name in case.get("must_include", []):
        if not refs[name] & in_answer:
            failures.append(f"falta la cifra {name} ({', '.join(map(str, refs[name]))})")
    if any_of := case.get("must_include_any"):
        ok = any(refs[n] & in_answer for n in any_of)
        if not ok and not (case.get("or_asks_question") and "?" in answer):
            failures.append(f"no incluye ninguna de {any_of}")
    for pattern in case.get("must_include_text", []):
        if not re.search(pattern, answer, re.IGNORECASE):
            failures.append(f"no menciona /{pattern}/")
    if (wanted := case.get("tools_any")) and not set(wanted) & set(tools):
        failures.append(f"no usó ninguna de {wanted}")
    for banned in case.get("tools_none", []):
        if banned in tools:
            failures.append(f"usó {banned}")
    if (n := case.get("proposals")) is not None and len(proposals) != n:
        failures.append(f"propuso {len(proposals)} borradores, se esperaban {n}")
    amounts = case.get("proposal_amounts")
    if amounts and sorted(proposals) != sorted(Decimal(a) for a in amounts):
        failures.append(f"montos propuestos {proposals}, esperados {amounts}")
    return Grade(passed=not failures, failures=failures)
