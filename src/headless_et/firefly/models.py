"""Typed models for the subset of the Firefly III API v1 that the service uses.

Firefly returns amounts as decimal strings (``"12.500000000000"``) and dates as ISO-8601
datetimes. Models parse them into ``Decimal`` and ``datetime`` so no float ever touches money.
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_serializer


class TransactionType(StrEnum):
    WITHDRAWAL = "withdrawal"
    DEPOSIT = "deposit"
    TRANSFER = "transfer"


class _FireflyModel(BaseModel):
    # Firefly adds fields between versions; keep what we know and ignore the rest.
    model_config = ConfigDict(extra="ignore", populate_by_name=True)


class TransactionSplit(_FireflyModel):
    """One journal (split) inside a transaction group, as Firefly returns it."""

    transaction_journal_id: str
    type: TransactionType
    date: datetime
    amount: Decimal
    description: str
    currency_code: str | None = None
    source_id: str | None = None
    source_name: str | None = None
    destination_id: str | None = None
    destination_name: str | None = None
    category_id: str | None = None
    category_name: str | None = None
    budget_id: str | None = None
    budget_name: str | None = None
    tags: list[str] = Field(default_factory=list)
    notes: str | None = None
    external_id: str | None = None
    external_url: str | None = None
    foreign_amount: Decimal | None = None
    foreign_currency_code: str | None = None

    @property
    def counterparty(self) -> str | None:
        """The merchant / payer side of the movement, from the user's point of view."""
        if self.type is TransactionType.DEPOSIT:
            return self.source_name
        return self.destination_name


class TransactionGroup(_FireflyModel):
    """A Firefly transaction group (``/api/v1/transactions/{id}``)."""

    id: str
    group_title: str | None = None
    transactions: list[TransactionSplit]

    @classmethod
    def from_api(cls, data: dict[str, Any]) -> TransactionGroup:
        attributes = data.get("attributes", {})
        return cls(id=str(data["id"]), **attributes)

    @property
    def first(self) -> TransactionSplit:
        return self.transactions[0]


class Pagination(_FireflyModel):
    total: int = 0
    count: int = 0
    per_page: int = 0
    current_page: int = 1
    total_pages: int = 1


class NewTransaction(_FireflyModel):
    """A single-split transaction to store, or the incoming evidence to deduplicate.

    ``merchant`` is the counterparty name: it goes to ``destination_name`` on a withdrawal and to
    ``source_name`` on a deposit unless explicit account fields are given.
    """

    type: TransactionType = TransactionType.WITHDRAWAL
    date: datetime | date
    amount: Decimal = Field(gt=0)
    description: str
    merchant: str | None = None
    currency_code: str | None = None
    source_id: str | None = None
    source_name: str | None = None
    destination_id: str | None = None
    destination_name: str | None = None
    category_name: str | None = None
    budget_id: str | None = None
    tags: list[str] = Field(default_factory=list)
    notes: str | None = None
    external_id: str | None = None
    external_url: str | None = None

    @property
    def counterparty(self) -> str | None:
        if self.merchant:
            return self.merchant
        if self.type is TransactionType.DEPOSIT:
            return self.source_name
        return self.destination_name

    @property
    def day(self) -> date:
        return self.date.date() if isinstance(self.date, datetime) else self.date

    @field_serializer("amount")
    def _serialize_amount(self, value: Decimal) -> str:
        return format(value, "f")

    def to_split_payload(self) -> dict[str, Any]:
        """Build the split body for ``POST /api/v1/transactions``."""
        payload: dict[str, Any] = {
            "type": self.type.value,
            "date": self.date.isoformat(),
            "amount": format(self.amount, "f"),
            "description": self.description,
        }
        source_name = self.source_name
        destination_name = self.destination_name
        if self.merchant:
            if self.type is TransactionType.DEPOSIT and not (self.source_id or source_name):
                source_name = self.merchant
            elif self.type is TransactionType.WITHDRAWAL and not (
                self.destination_id or destination_name
            ):
                destination_name = self.merchant
        optional: dict[str, Any] = {
            "currency_code": self.currency_code,
            "source_id": self.source_id,
            "source_name": source_name,
            "destination_id": self.destination_id,
            "destination_name": destination_name,
            "category_name": self.category_name,
            "budget_id": self.budget_id,
            "tags": self.tags or None,
            "notes": self.notes,
            "external_id": self.external_id,
            "external_url": self.external_url,
        }
        payload.update({k: v for k, v in optional.items() if v is not None})
        return payload


class Account(_FireflyModel):
    """A Firefly account (``/api/v1/accounts``), with its balance as Firefly computes it."""

    id: str
    name: str
    type: str
    currency_code: str | None = None
    current_balance: Decimal = Decimal(0)
    active: bool = True
    include_net_worth: bool = True

    @classmethod
    def from_api(cls, data: dict[str, Any]) -> Account:
        attributes = data.get("attributes", {})
        return cls(id=str(data["id"]), **attributes)


class AttachmentRef(_FireflyModel):
    id: str
    filename: str
    title: str | None = None


class TransactionLinkRef(_FireflyModel):
    id: str
    link_type_id: str
    inward_id: str
    outward_id: str
