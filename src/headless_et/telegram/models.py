from __future__ import annotations

from datetime import date
from decimal import Decimal

from pydantic import BaseModel, Field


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

    @property
    def external_id(self) -> str:
        """Stable evidence id: the Telegram message that originated the movement."""
        return f"telegram:{self.chat_id}:{self.message_id}"

    @property
    def tags(self) -> list[str]:
        return ["telegram"]
