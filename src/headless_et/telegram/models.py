from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, Field

from headless_et.accounts.groups import Group
from headless_et.accounts.specs import (
    AccountChange,
    AccountGroupChange,
    NewAccount,
    NewRecurring,
    RecurringChange,
)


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
    group: Group | None = None
    """«personal» or «familiar». None: the person picks it with the buttons on the draft."""
    account_id: str | None = None
    """Asset account the expense comes out of (the group's default if not set)."""
    account_name: str | None = None
    requested_group: Group | None = None
    """Group the person named in the message, if any."""
    groups_available: list[Group] = Field(default_factory=list)
    """Groups with accounts, so the draft offers only those."""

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
    group: Group = "personal"


class ActionDraft(BaseModel):
    """A change to accounts or recurrences the agent proposed, waiting for confirmation."""

    draft_id: str
    chat_id: int
    new_account: NewAccount | None = None
    account_group: AccountGroupChange | None = None
    account_change: AccountChange | None = None
    new_recurring: NewRecurring | None = None
    recurring_change: RecurringChange | None = None

    @property
    def spec(
        self,
    ) -> NewAccount | AccountGroupChange | AccountChange | NewRecurring | RecurringChange:
        for value in (
            self.new_account,
            self.account_group,
            self.account_change,
            self.new_recurring,
            self.recurring_change,
        ):
            if value is not None:
                return value
        raise ValueError("empty action draft")

    def summary(self) -> str:
        return self.spec.summary()
