from __future__ import annotations

from datetime import date
from decimal import Decimal

from pydantic import BaseModel, Field


class Candidate(BaseModel):
    """An existing ledger movement that may be the same expense the user just typed."""

    group_id: str
    journal_id: str
    label: str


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
    candidates: list[Candidate] = Field(default_factory=list)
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
        return ["telegram"]
