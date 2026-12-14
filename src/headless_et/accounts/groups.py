"""The two groups of accounts in the one Firefly ledger: «personal» and «familiar».

Firefly has no notion of account groups, so the group lives in each asset account's notes:

    grupo: familiar

An asset account without that line is personal, so a ledger that never used groups keeps
working as before. Add ``principal`` (``grupo: familiar, principal``) to mark the account the
bot uses by default for that group's expenses.

Budgets are global in Firefly and their names must be unique, so a budget of the familiar group
carries the group in its name: «Supermercado (Familiar)». A budget without a suffix is personal.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Literal

Group = Literal["personal", "familiar"]
GROUPS: tuple[Group, ...] = ("personal", "familiar")
DEFAULT_GROUP: Group = "personal"

LABELS: dict[str, str] = {"personal": "Personal", "familiar": "Familiar"}
ICONS: dict[str, str] = {"personal": "👤", "familiar": "👨‍👩‍👧"}

_NOTES_RE = re.compile(r"^\s*grupo\s*:\s*([a-záéíóú]+)\s*(?:,\s*(principal))?\s*$", re.I | re.M)
_BUDGET_RE = re.compile(r"^(?P<base>.*\S)\s*\((?P<group>personal|familiar)\)\s*$", re.I)
_ALIASES: dict[str, Group] = {
    "personal": "personal",
    "mio": "personal",
    "mia": "personal",
    "familiar": "familiar",
    "familia": "familiar",
    "casa": "familiar",
    "hogar": "familiar",
}


def _fold(text: str | None) -> str:
    text = unicodedata.normalize("NFKD", text or "")
    return "".join(c for c in text if not unicodedata.combining(c)).casefold().strip()


def normalize_group(value: str | None) -> Group | None:
    """«Familia», «familiar», «casa» -> familiar; «personal» -> personal; else None."""
    return _ALIASES.get(_fold(value))


def label(group: str | None) -> str:
    return f"{ICONS.get(group or '', '')} {LABELS.get(group or '', group or '')}".strip()


def group_from_notes(notes: str | None) -> tuple[Group, bool]:
    """(group, is_main_account) from an asset account's notes."""
    match = _NOTES_RE.search(notes or "")
    if not match:
        return DEFAULT_GROUP, False
    return normalize_group(match.group(1)) or DEFAULT_GROUP, bool(match.group(2))


def notes_for(group: Group, *, main: bool = False, extra: str | None = None) -> str:
    line = f"grupo: {group}" + (", principal" if main else "")
    return f"{line}\n{extra}" if extra else line


def budget_name(base: str, group: Group) -> str:
    """Firefly name of the budget ``base`` of ``group``."""
    base = split_budget_name(base)[0]
    return base if group == DEFAULT_GROUP else f"{base} ({LABELS[group]})"


def split_budget_name(name: str) -> tuple[str, Group]:
    """«Supermercado (Familiar)» -> («Supermercado», familiar); «Viajes» -> («Viajes», personal)."""
    match = _BUDGET_RE.match(name or "")
    if not match:
        return (name or "").strip(), DEFAULT_GROUP
    return match.group("base"), normalize_group(match.group("group")) or DEFAULT_GROUP
