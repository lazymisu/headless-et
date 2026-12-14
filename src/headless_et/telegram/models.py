from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, Field


class Candidate(BaseModel):
    """An existing ledger movement that may be the same expense the user just typed."""

    group_id: str
    journal_id: str
    label: str


class Evidence(BaseModel):
    """A file the user sent (receipt photo, voice note), attached to the movement on write."""

    file_id: str
    filename: str
    mime_type: str


class ExpenseDraft(BaseModel):
    """A parsed, not-yet-confirmed expense. Lives in Redis until confirmed or expired."""

    draft_id: str
    chat_id: int
    message_id: int
    amount: Decimal = Field(gt=0)
    currency: str
    description: str
    date: date
    source_text: str
    source: Literal["text", "photo", "voice"] = "text"
    merchant: str | None = None
    evidence: Evidence | None = None
    details: list[str] = Field(default_factory=list)
    """Extra lines shown with the draft (receipt items, transcript, validation warnings)."""
    candidates: list[Candidate] = Field(default_factory=list)
    category: str | None = None
    """Suggested by the categorizer; written only when the user confirms the draft."""
    budget: str | None = None
    """Budget with the same name as ``category``, if there is one."""
    seq: int = 0
    """Position when one message holds several expenses (proposed by the agent)."""
    proposed_by_agent: bool = False

    @property
    def external_id(self) -> str:
        """Stable evidence id: the Telegram message that originated the movement."""
        base = f"telegram:{self.chat_id}:{self.message_id}"
        return f"{base}:{self.seq}" if self.seq else base

    @property
    def tags(self) -> list[str]:
        extra = {"photo": ["recibo"], "voice": ["nota-de-voz"]}.get(self.source, [])
        return ["telegram", *extra]


class BudgetDraft(BaseModel):
    """A monthly budget the agent proposed, waiting for the user's confirmation."""

    draft_id: str
    chat_id: int
    name: str
    amount: Decimal = Field(gt=0)
    currency: str
    previous: str | None = None
    """Current amount of this budget, formatted, if it already has one."""
