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
    budget_name: str | None = None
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
            "budget_name": None if self.budget_id else self.budget_name,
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
    account_role: str | None = None
    """``ccAsset`` marks a credit card kept as an asset account."""
    monthly_payment_date: datetime | None = None
    """Credit cards: the day of the month the statement is due."""
    credit_card_type: str | None = None
    notes: str | None = None
    """Free text. ``grupo: familiar`` puts an asset account in the familiar group."""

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


class Budget(_FireflyModel):
    """A Firefly budget (``/api/v1/budgets``)."""

    id: str
    name: str
    active: bool = True
    auto_budget_type: str | None = None
    """``reset``, ``rollover``, ``adjusted`` or None (no automatic amount)."""
    auto_budget_period: str | None = None
    auto_budget_amount: Decimal | None = None
    currency_code: str | None = None

    @classmethod
    def from_api(cls, data: dict[str, Any]) -> Budget:
        return cls(id=str(data["id"]), **data.get("attributes", {}))


class BudgetLimit(_FireflyModel):
    """The amount of a budget for one period (``/api/v1/budgets/{id}/limits``)."""

    id: str
    budget_id: str
    start: datetime
    end: datetime
    amount: Decimal
    currency_code: str | None = None

    @classmethod
    def from_api(cls, data: dict[str, Any]) -> BudgetLimit:
        return cls(id=str(data["id"]), **data.get("attributes", {}))


class Bill(_FireflyModel):
    """A Firefly bill / subscription (``/api/v1/bills``), with the dates Firefly computes.

    ``pay_dates`` and ``paid_dates`` are only filled when the list is asked with start/end.
    """

    id: str
    name: str
    active: bool = True
    amount_min: Decimal
    amount_max: Decimal
    currency_code: str | None = None
    repeat_freq: str | None = None
    pay_dates: list[datetime] = Field(default_factory=list)
    paid_dates: list[datetime] = Field(default_factory=list)

    @classmethod
    def from_api(cls, data: dict[str, Any]) -> Bill:
        attributes = dict(data.get("attributes", {}))
        # paid_dates come as objects ({date, transaction_group_id, ...}).
        attributes["paid_dates"] = [
            p["date"] if isinstance(p, dict) else p for p in attributes.get("paid_dates") or []
        ]
        attributes["pay_dates"] = attributes.get("pay_dates") or []
        return cls(id=str(data["id"]), **attributes)


class RecurrenceTransaction(_FireflyModel):
    """The transaction a recurrence creates each time it fires."""

    id: str | None = None
    description: str
    amount: Decimal
    currency_code: str | None = None
    source_id: str | None = None
    source_name: str | None = None
    destination_id: str | None = None
    destination_name: str | None = None
    category_name: str | None = None
    budget_name: str | None = None

    @field_serializer("amount")
    def _serialize_amount(self, value: Decimal) -> str:
        return format(value, "f")


class RecurrenceRepetition(_FireflyModel):
    type: str
    """``daily``, ``weekly``, ``ndom``, ``monthly`` or ``yearly``."""
    moment: str = ""
    """Monthly: the day of the month (``"15"``)."""
    skip: int = 0
    weekend: int = 1
    occurrences: list[date] = Field(default_factory=list)
    """Next dates Firefly will create the transaction on."""


class Recurrence(_FireflyModel):
    """A Firefly recurring transaction (``/api/v1/recurrences``)."""

    id: str
    type: TransactionType
    title: str
    active: bool = True
    first_date: date | None = None
    latest_date: date | None = None
    repeat_until: date | None = None
    notes: str | None = None
    repetitions: list[RecurrenceRepetition] = Field(default_factory=list)
    transactions: list[RecurrenceTransaction] = Field(default_factory=list)

    @classmethod
    def from_api(cls, data: dict[str, Any]) -> Recurrence:
        attributes = dict(data.get("attributes", {}))
        for key in ("first_date", "latest_date", "repeat_until"):
            if isinstance(attributes.get(key), str):
                attributes[key] = attributes[key][:10]
        reps = []
        for rep in attributes.get("repetitions") or []:
            rep = dict(rep)
            rep["moment"] = str(rep.get("moment") or "")
            rep["occurrences"] = [str(o)[:10] for o in rep.get("occurrences") or []]
            reps.append(rep)
        attributes["repetitions"] = reps
        txs = []
        for tx in attributes.get("transactions") or []:
            tx = {k: v for k, v in tx.items() if v is not None}
            for key in ("id", "source_id", "destination_id"):
                if key in tx:
                    tx[key] = str(tx[key])
            txs.append(tx)
        attributes["transactions"] = txs
        return cls(id=str(data["id"]), **attributes)

    @property
    def first(self) -> RecurrenceTransaction | None:
        return self.transactions[0] if self.transactions else None

    @property
    def next_date(self) -> date | None:
        dates = sorted(d for r in self.repetitions for d in r.occurrences)
        return dates[0] if dates else None


class Category(_FireflyModel):
    id: str
    name: str

    @classmethod
    def from_api(cls, data: dict[str, Any]) -> Category:
        return cls(id=str(data["id"]), **data.get("attributes", {}))
