"""FireflyLedgerWriter against the in-memory Firefly fake used by the client tests."""

import sys
from collections.abc import AsyncIterator
from datetime import date
from decimal import Decimal
from pathlib import Path

import httpx
import pytest

from headless_et.firefly import FireflyClient, Ledger
from headless_et.telegram.ledger import FireflyLedgerWriter, WriteOutcome
from headless_et.telegram.models import ExpenseDraft

sys.path.insert(0, str(Path(__file__).parents[1] / "firefly"))
from fake_firefly import FakeFirefly

pytestmark = pytest.mark.anyio


def make_draft(message_id: int = 7, description: str = "taxi") -> ExpenseDraft:
    return ExpenseDraft(
        draft_id="d",
        chat_id=1,
        message_id=message_id,
        amount=Decimal("18.00"),
        currency="PEN",
        description=description,
        date=date(2026, 12, 12),
        source_text=f"{description} 18 ayer",
    )


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def fake() -> FakeFirefly:
    return FakeFirefly()


@pytest.fixture
async def writer(fake: FakeFirefly) -> AsyncIterator[FireflyLedgerWriter]:
    async with FireflyClient(
        "http://firefly.test", "token", retry_backoff=0, transport=httpx.MockTransport(fake.handle)
    ) as client:
        yield FireflyLedgerWriter(Ledger(client), source_account_id="1")


async def test_creates_withdrawal_with_evidence(writer, fake):
    result = await writer.record(make_draft())
    assert result.outcome is WriteOutcome.CREATED
    split = fake.split(result.tx_id)
    assert split["type"] == "withdrawal"
    assert Decimal(split["amount"]) == Decimal("18")
    assert split["currency_code"] == "PEN"
    assert split["source_id"] == "1"
    assert split["external_id"] == "telegram:1:7"
    assert split["tags"] == ["telegram"]
    assert split["notes"] == "Telegram: taxi 18 ayer"
    assert "destination_name" not in split  # Firefly files it under "(no name)"


async def test_same_message_twice_is_not_duplicated(writer, fake):
    first = await writer.record(make_draft())
    second = await writer.record(make_draft())
    assert second.outcome is WriteOutcome.UNCHANGED
    assert second.tx_id == first.tx_id
    assert len(fake.groups) == 1


async def test_card_charge_with_other_external_id_is_offered_as_candidate(writer, fake):
    # The card email already booked a same-amount charge the day after, with its own id.
    gid = fake.add(
        date=date(2026, 12, 13),
        amount="18",
        description="CABIFY LIMA",
        destination_name="CABIFY LIMA",
        external_id="gmail:abc",
    )
    result = await writer.record(make_draft())
    assert result.outcome is WriteOutcome.AMBIGUOUS
    assert [c.group_id for c in result.candidates] == [gid]
    assert not fake.writes()

    enriched = await writer.record_into(make_draft(), result.candidates[0])
    assert enriched.outcome is WriteOutcome.ENRICHED
    split = fake.split(gid)
    assert split["external_id"] == "gmail:abc"  # card evidence stays
    assert "telegram" in split["tags"]
    assert "Telegram: taxi 18 ayer" in split["notes"]
    assert len(fake.groups) == 1


async def test_matching_description_enriches_automatically(writer, fake):
    gid = fake.add(
        date=date(2026, 12, 12), amount="18", description="Uber", destination_name="UBER TRIP"
    )
    result = await writer.record(make_draft(description="uber"))
    assert result.outcome is WriteOutcome.ENRICHED
    assert result.tx_id == gid
    assert fake.split(gid)["external_id"] == "telegram:1:7"


async def test_record_as_new_skips_matching(writer, fake):
    fake.add(date=date(2026, 12, 12), amount="18", description="CABIFY", external_id="gmail:x")
    result = await writer.record_as_new(make_draft())
    assert result.outcome is WriteOutcome.CREATED
    assert len(fake.groups) == 2


async def test_two_telegram_messages_same_amount_are_two_expenses(writer, fake):
    first = await writer.record(make_draft(description="uber"))
    other = make_draft(description="uber")
    other = other.model_copy(update={"message_id": other.message_id + 1})
    second = await writer.record(other)
    assert first.outcome is WriteOutcome.CREATED
    # Not merged into the first message: the writer tries to create it. (The fake's duplicate
    # hash ignores external_id, so it may refuse; the point is that nothing was enriched.)
    assert second.outcome in {WriteOutcome.CREATED, WriteOutcome.DUPLICATE}
    assert not [r for r in fake.writes() if r.method == "PUT"]
