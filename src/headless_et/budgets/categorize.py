"""Suggest a category (and budget) for a new expense, without the LLM.

Two sources, in order:

1. **Your own history**: the category you used most for the same merchant or description in
   the last six months. Your choices in Firefly always win over the built-in rules.
2. **Keyword rules**: a small built-in list for common Peruvian merchants and words, which
   ``CATEGORY_RULES_FILE`` (JSON ``{"Categoría": ["palabra", ...]}``) can extend or override.

The suggestion is shown in the draft, so nothing is filed without the user's confirmation. If a
budget has the same name as the category, the expense is assigned to it as well.
"""

from __future__ import annotations

import json
import re
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import Literal, Protocol

from headless_et.accounts.groups import DEFAULT_GROUP, Group, split_budget_name
from headless_et.agent.ledger_view import LedgerView, Movement
from headless_et.agent.primitives import _fold
from headless_et.budgets.plans import same_name
from headless_et.firefly import normalize_merchant

DEFAULT_RULES: dict[str, list[str]] = {
    "Restaurantes": [
        "restaurante",
        "almuerzo",
        "cena",
        "desayuno",
        "lonche",
        "menu",
        "polleria",
        "chifa",
        "cevicheria",
        "pizza",
        "hamburguesa",
        "sanguche",
        "cafe",
        "cafeteria",
        "starbucks",
        "kfc",
        "mcdonalds",
        "bembos",
        "papa johns",
        "dominos",
        "rappi",
        "pedidosya",
        "delivery",
    ],
    "Supermercado": [
        "supermercado",
        "mercado",
        "bodega",
        "tambo",
        "oxxo",
        "plaza vea",
        "plazavea",
        "wong",
        "metro",
        "tottus",
        "vivanda",
        "mass",
        "makro",
        "minimarket",
        "abarrotes",
        "verduras",
    ],
    "Transporte": [
        "taxi",
        "uber",
        "cabify",
        "didi",
        "indrive",
        "indriver",
        "bus",
        "combi",
        "micro",
        "metropolitano",
        "corredor",
        "pasaje",
        "peaje",
        "gasolina",
        "grifo",
        "primax",
        "repsol",
        "pecsa",
        "estacionamiento",
        "cochera",
    ],
    "Servicios": [
        "luz",
        "agua",
        "internet",
        "enel",
        "luz del sur",
        "sedapal",
        "movistar",
        "claro",
        "entel",
        "bitel",
        "calidda",
        "gas",
        "celular",
        "recarga",
    ],
    "Salud": [
        "farmacia",
        "botica",
        "inkafarma",
        "mifarma",
        "clinica",
        "medico",
        "doctor",
        "consulta",
        "dentista",
        "laboratorio",
        "medicinas",
        "pastillas",
        "seguro",
    ],
    "Entretenimiento": [
        "cine",
        "cineplanet",
        "cinemark",
        "netflix",
        "spotify",
        "disney",
        "hbo",
        "prime video",
        "youtube",
        "steam",
        "playstation",
        "concierto",
        "teatro",
        "entradas",
    ],
    "Compras": [
        "ripley",
        "saga",
        "falabella",
        "oechsle",
        "amazon",
        "mercado libre",
        "aliexpress",
        "temu",
        "shein",
        "ropa",
        "zapatillas",
        "zapatos",
        "polo",
    ],
    "Hogar": [
        "alquiler",
        "mantenimiento",
        "promart",
        "sodimac",
        "maestro",
        "limpieza",
        "lavanderia",
    ],
    "Educación": ["curso", "universidad", "colegio", "matricula", "libro", "libreria", "udemy"],
    "Viajes": ["hotel", "airbnb", "vuelo", "latam", "jetsmart", "booking", "hostal"],
    "Mascotas": ["veterinaria", "veterinario", "mascota", "perro", "gato"],
}


def load_rules(path: str | None) -> dict[str, list[str]]:
    """Built-in rules, extended or overridden per category by the JSON file at ``path``."""
    rules = {k: list(v) for k, v in DEFAULT_RULES.items()}
    if path:
        extra = json.loads(Path(path).read_text(encoding="utf-8"))
        if not isinstance(extra, dict):
            raise ValueError("CATEGORY_RULES_FILE debe ser un objeto {categoría: [palabras]}")
        for category, words in extra.items():
            rules[str(category)] = [str(w) for w in words]
    return rules


@dataclass(frozen=True)
class Categorization:
    category: str
    reason: Literal["history", "rule"]
    budget: str | None = None


class Categorizer(Protocol):
    async def suggest(self, description: str, merchant: str | None) -> Categorization | None: ...

    async def budget_for(self, category: str, group: Group) -> str | None:
        """The budget of ``group`` that covers ``category``, if there is one."""
        ...


class BudgetNames(Protocol):
    async def names(self) -> list[str]: ...


def _key(text: str | None) -> str:
    return normalize_merchant(text or "") if text else ""


class RuleCategorizer:
    def __init__(
        self,
        view: LedgerView | None = None,
        *,
        rules: dict[str, list[str]] | None = None,
        budgets: BudgetNames | None = None,
        history_days: int = 180,
        cache_seconds: float = 1800,
        today: Callable[[], date] = date.today,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._view = view
        self._budgets = budgets
        self._history_days = history_days
        self._cache_seconds = cache_seconds
        self._today = today
        self._clock = clock
        self._patterns = [
            (category, re.compile(r"\b(" + "|".join(re.escape(_fold(w)) for w in words) + r")\b"))
            for category, words in (rules or DEFAULT_RULES).items()
            if words
        ]
        self._history: dict[str, Counter[str]] | None = None
        self._budget_names: list[str] | None = None
        self._loaded_at = float("-inf")

    async def _refresh(self) -> None:
        if self._clock() - self._loaded_at < self._cache_seconds:
            return
        history: dict[str, Counter[str]] = {}
        if self._view is not None:
            today = self._today()
            movements = await self._view.movements(
                today - timedelta(days=self._history_days), today
            )
            for m in movements:
                self._learn(history, m)
        self._history = history
        self._budget_names = await self._budgets.names() if self._budgets else []
        self._loaded_at = self._clock()

    @staticmethod
    def _learn(history: dict[str, Counter[str]], m: Movement) -> None:
        if m.type != "withdrawal" or not m.category:
            return
        for key in {_key(m.counterparty), _key(m.description)}:
            if key and key not in {"no name", "(no name)"}:
                history.setdefault(key, Counter())[m.category] += 1

    def _from_rules(self, description: str, merchant: str | None) -> str | None:
        text = f"{_fold(description)} {_fold(merchant)}"
        for category, pattern in self._patterns:
            if pattern.search(text):
                return category
        return None

    async def suggest(self, description: str, merchant: str | None) -> Categorization | None:
        try:
            await self._refresh()
        except Exception:
            # Without history or budgets, the keyword rules still work.
            self._history, self._budget_names = self._history or {}, self._budget_names or []
        found: Categorization | None = None
        for key in (_key(merchant), _key(description)):
            counts = (self._history or {}).get(key) if key else None
            if counts:
                found = Categorization(counts.most_common(1)[0][0], "history")
                break
        if found is None:
            category = self._from_rules(description, merchant)
            if category is None:
                return None
            found = Categorization(category, "rule")
        return Categorization(found.category, found.reason, self._budget(found.category))

    def _budget(self, category: str, group: Group = DEFAULT_GROUP) -> str | None:
        for name in self._budget_names or []:
            base, budget_group = split_budget_name(name)
            if budget_group == group and same_name(base, category):
                return name
        return None

    async def budget_for(self, category: str, group: Group) -> str | None:
        try:
            await self._refresh()
        except Exception:
            self._history, self._budget_names = self._history or {}, self._budget_names or []
        return self._budget(category, group)
