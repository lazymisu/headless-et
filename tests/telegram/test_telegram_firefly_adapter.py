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
from headless_et.telegram.models import Evidence, ExpenseDraft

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


# ------------------------------------------------------------------ evidence files


class FakeFiles:
    def __init__(self, fail: bool = False) -> None:
        self.fail = fail

    async def download(self, file_id: str) -> bytes:
        if self.fail:
            raise RuntimeError("telegram down")
        return f"bytes-of-{file_id}".encode()


def photo_draft(message_id: int = 8) -> ExpenseDraft:
    return make_draft(message_id, description="Tambo+").model_copy(
        update={
            "source": "photo",
            "merchant": "Tambo+ Miraflores",
            "source_text": "recibo (foto): Tambo+ Miraflores, PEN 18.00, 2026-12-12",
            "evidence": Evidence(file_id="big", filename="recibo-8.jpg", mime_type="image/jpeg"),
        }
    )


@pytest.fixture
async def evidence_writer(fake: FakeFirefly) -> AsyncIterator[FireflyLedgerWriter]:
    async with FireflyClient(
        "http://firefly.test", "token", retry_backoff=0, transport=httpx.MockTransport(fake.handle)
    ) as client:
        yield FireflyLedgerWriter(Ledger(client), source_account_id="1", evidence=FakeFiles())


async def test_photo_is_attached_to_the_new_journal(evidence_writer, fake):
    result = await evidence_writer.record(photo_draft())
    assert result.outcome is WriteOutcome.CREATED and result.evidence_attached is True
    split = fake.split(result.tx_id)
    assert split["destination_name"] == "Tambo+ Miraflores"
    assert split["tags"] == ["telegram", "recibo"]
    ((att_id, att),) = fake.attachments.items()
    assert att["attachable_type"] == "TransactionJournal"
    assert att["attachable_id"] == split["transaction_journal_id"] == result.journal_id
    assert att["filename"] == "recibo-8.jpg"
    assert fake.uploads[att_id] == b"bytes-of-big"


async def test_photo_enriching_card_charge_attaches_to_that_journal(evidence_writer, fake):
    gid = fake.add(
        date=date(2026, 12, 12),
        amount="18",
        description="TAMBO MIRAFLORES",
        destination_name="TAMBO+ MIRAFLORES",
        external_id="gmail:card1",
    )
    result = await evidence_writer.record(photo_draft())
    assert result.tx_id == gid and result.evidence_attached is True
    ((_, att),) = fake.attachments.items()
    assert att["attachable_id"] == fake.split(gid)["transaction_journal_id"]


async def test_retry_of_same_message_does_not_attach_twice(evidence_writer, fake):
    await evidence_writer.record(photo_draft())
    again = await evidence_writer.record(photo_draft())
    assert again.outcome is WriteOutcome.UNCHANGED
    assert len(fake.attachments) == 1


async def test_attachment_failure_keeps_the_expense(fake):
    async with FireflyClient(
        "http://firefly.test", "token", retry_backoff=0, transport=httpx.MockTransport(fake.handle)
    ) as client:
        writer = FireflyLedgerWriter(Ledger(client), evidence=FakeFiles(fail=True))
        result = await writer.record(photo_draft())
    assert result.outcome is WriteOutcome.CREATED
    assert result.evidence_attached is False
    assert len(fake.groups) == 1 and fake.attachments == {}


async def test_text_drafts_report_no_evidence(evidence_writer):
    result = await evidence_writer.record(make_draft())
    assert result.evidence_attached is None
