from __future__ import annotations

import json
from datetime import date
from decimal import Decimal

import pytest
from fake_firefly import FakeFirefly

from headless_et.firefly import (
    FireflyClient,
    FireflyDuplicateError,
    FireflyNotFoundError,
    NewTransaction,
    TransactionType,
)

pytestmark = pytest.mark.anyio


async def test_create_sends_typed_payload_and_parses_response(
    client: FireflyClient, fake: FakeFirefly
) -> None:
    tx = NewTransaction(
        date=date(2026, 12, 10),
        amount=Decimal("45.90"),
        description="Almuerzo",
        merchant="Tanta",
        source_name="Visa BCP",
        category_name="Restaurantes",
        tags=["telegram"],
        external_id="tg:123",
    )
    group = await client.create_transaction(tx)

    body = json.loads(fake.writes()[0].content)
    assert body["error_if_duplicate_hash"] is True
    split = body["transactions"][0]
    assert split["amount"] == "45.90"
    assert split["destination_name"] == "Tanta"
    assert split["source_name"] == "Visa BCP"
    assert "budget_id" not in split  # unset fields are not sent

    assert group.first.amount == Decimal("45.90")
    assert group.first.counterparty == "Tanta"
    assert group.first.type is TransactionType.WITHDRAWAL
    assert fake.requests[0].headers["Authorization"] == "Bearer token"


async def test_deposit_merchant_goes_to_source(client: FireflyClient, fake: FakeFirefly) -> None:
    tx = NewTransaction(
        type=TransactionType.DEPOSIT,
        date=date(2026, 12, 1),
        amount=Decimal("3000"),
        description="Sueldo",
        merchant="Empresa SAC",
        destination_name="Cuenta sueldo",
    )
    await client.create_transaction(tx)
    split = json.loads(fake.writes()[0].content)["transactions"][0]
    assert split["source_name"] == "Empresa SAC"
    assert split["destination_name"] == "Cuenta sueldo"


async def test_duplicate_hash_raises_typed_error(client: FireflyClient, fake: FakeFirefly) -> None:
    fake.add(date=date(2026, 12, 10), amount="10", description="Cafe")
    with pytest.raises(FireflyDuplicateError) as info:
        await client.create_transaction(
            NewTransaction(date=date(2026, 12, 10), amount=Decimal("10"), description="Cafe")
        )
    assert info.value.status_code == 422
    assert "transactions.0.description" in info.value.errors


async def test_not_found(client: FireflyClient) -> None:
    with pytest.raises(FireflyNotFoundError):
        await client.get_transaction("999")


async def test_iter_transactions_follows_pagination(
    client: FireflyClient, fake: FakeFirefly
) -> None:
    for day in range(1, 6):
        fake.add(date=date(2026, 12, day), amount="1", description=f"t{day}")
    fake.add(date=date(2026, 11, 1), amount="1", description="out of range")

    groups = [g async for g in client.iter_transactions(date(2026, 12, 1), date(2026, 12, 31))]

    assert sorted(g.first.description for g in groups) == ["t1", "t2", "t3", "t4", "t5"]
    pages = [r.url.params["page"] for r in fake.requests]
    assert pages == ["1", "2", "3"]


async def test_find_by_external_id_escapes_and_filters_exactly(
    client: FireflyClient, fake: FakeFirefly
) -> None:
    fake.add(date=date(2026, 12, 1), amount="5", description="a", external_id='gmail:"x"')
    fake.add(date=date(2026, 12, 1), amount="5", description="b", external_id="gmail:other")

    groups = await client.find_by_external_id('gmail:"x"')

    assert [g.first.description for g in groups] == ["a"]
    assert fake.requests[0].url.params["query"] == 'external_id_is:"gmail:\\"x\\""'


async def test_update_only_sends_changes(client: FireflyClient, fake: FakeFirefly) -> None:
    gid = fake.add(date=date(2026, 12, 1), amount="5", description="a")
    journal = fake.split(gid)["transaction_journal_id"]

    group = await client.update_transaction(gid, journal, {"category_name": "Comida"})

    body = json.loads(fake.writes()[0].content)
    assert body["transactions"] == [{"transaction_journal_id": journal, "category_name": "Comida"}]
    assert group.first.category_name == "Comida"
    assert group.first.description == "a"


async def test_upload_attachment_creates_then_uploads(
    client: FireflyClient, fake: FakeFirefly
) -> None:
    ref = await client.upload_attachment("7", "recibo.jpg", b"\xff\xd8jpeg", title="Recibo")

    assert fake.attachments[ref.id]["attachable_type"] == "TransactionJournal"
    assert fake.attachments[ref.id]["attachable_id"] == "7"
    assert fake.uploads[ref.id] == b"\xff\xd8jpeg"
    assert fake.requests[1].headers["Content-Type"] == "application/octet-stream"


async def test_link_transactions(client: FireflyClient, fake: FakeFirefly) -> None:
    link = await client.link_transactions("1", "10", "11", notes="mismo gasto")
    assert (link.inward_id, link.outward_id) == ("10", "11")
    assert fake.links[0]["notes"] == "mismo gasto"
